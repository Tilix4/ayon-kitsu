import time
from typing import TYPE_CHECKING, Any, Optional

import ayon_api
import gazu
from ayon_api.operations import (
    OperationsSession,
    create_entity_id,
    prepare_changes,
)
from nxtools import logging

if TYPE_CHECKING:
    from .processor import KitsuProcessor

from .utils import (
    CONSTANT_KITSU_MODELS,
    calculate_end_frame,
    create_name_and_label,
    get_asset_types,
    get_ayon_users_by_email,
    get_persons_by_id,
    get_persons_to_update,
    get_statuses,
    get_task_persons,
    get_task_types,
    parse_attrib,
    preprocess_asset,
    preprocess_task,
)
from .utils import move_folders_by_asset_type


def get_assets(
    kitsu_project_id: str, asset_types: dict[str, str]
) -> list[dict[str, str]]:
    assets: list[dict[str, str]] = []
    for record in gazu.asset.all_assets_for_project(kitsu_project_id):
        assets.append(preprocess_asset(kitsu_project_id, record, asset_types))
    return assets


def get_tasks(
    kitsu_project_id: str,
    task_types: dict[str, str],
    task_statuses: dict[str, str],
    persons_by_id: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Fetch and preprocess project tasks with AYON assignee names.

    Args:
        kitsu_project_id: Kitsu project whose tasks are fetched.
        task_types: Kitsu task type names keyed by type ID.
        task_statuses: Kitsu task status names keyed by status ID.
        persons_by_id: Kitsu persons keyed by ID for resolving task assignees.
    """
    ayon_users_by_email = get_ayon_users_by_email()

    tasks: list[dict[str, Any]] = []
    for record in gazu.task.all_tasks_for_project(kitsu_project_id):
        record["persons"] = get_task_persons(record, persons_by_id)
        tasks.append(
            preprocess_task(
                record,
                task_types,
                task_statuses,
                ayon_users_by_email,
            )
        )
    return tasks


def get_casting_links(
    shots: list[dict[str, Any]],
    assets: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Get casting links for shots and assets.

    Fetche casting data from Kitsu for all shots and assets, group them by
    target entity, and create SyncCasting entities. Each SyncCasting entity
    contains the complete desired state (asset_ids with occurence counts) for
    full reconciliation, including deletion of stale links.

    Args:
        shots: List of shot dictionaries from gazu API, each containing at
            least
            an "id" field.
        assets: List of asset dictionaries from gazu API, each containing at
            least an "id" field.

    Returns:
        List of SyncCasting entity dictionaries. Each entity contains:
            - id: Unique identifier (format: "sync-casting-{target_id}")
            - type: "SyncCasting"
            - target_id: Kitsu ID of the shot or asset
            - target_type: "Shot" or "Asset"
            - asset_ids: Dictionary mapping asset Kitsu IDs to occurence counts
    """
    casting_entities: list[dict[str, Any]] = []

    # Get casting for shots (which assets are in each shot)
    for shot in shots:
        shot_id = shot.get("id")
        if not shot_id:
            continue
        try:
            casting = gazu.casting.get_shot_casting(shot)
        except Exception as e:
            logging.debug(f"Unable to fetch casting for shot {shot_id}: {e}")
            continue

        # Extract asset_ids with occurence count
        asset_ids: dict[str, int] = {}
        for item in casting or []:
            if isinstance(item, dict):
                asset_id = item.get("asset_id")
                nb_occurences = item.get("nb_occurences", 1)
            else:
                asset_id = item
                nb_occurences = 1
            if asset_id:
                asset_ids[asset_id] = (
                    asset_ids.get(asset_id, 0) + nb_occurences
                )

        # Create SyncCasting entity for this shot
        casting_entities.append({
            "id": f"sync-casting-{shot_id}",
            "type": "SyncCasting",
            "target_id": shot_id,
            "target_type": "Shot",
            "asset_ids": asset_ids,
        })

    # Get casting for assets (asset dependencies / nested assets)
    for asset in assets:
        asset_id = asset.get("id")
        if not asset_id:
            continue
        try:
            casting = gazu.casting.get_asset_casting(asset)
        except Exception as e:
            logging.debug(f"Unable to fetch casting for asset {asset_id}: {e}")
            continue

        # Extract asset_ids with occurence count
        asset_ids: dict[str, int] = {}
        for item in casting or []:
            if isinstance(item, dict):
                linked_asset_id = item.get("asset_id")
                nb_occurences = item.get("nb_occurences", 1)
            else:
                linked_asset_id = item
                nb_occurences = 1
            if linked_asset_id:
                asset_ids[linked_asset_id] = (
                    asset_ids.get(linked_asset_id, 0) + nb_occurences
                )

        # Create SyncCasting entity for this asset
        casting_entities.append({
            "id": f"sync-casting-{asset_id}",
            "type": "SyncCasting",
            "target_id": asset_id,
            "target_type": "Asset",
            "asset_ids": asset_ids,
        })

    logging.debug(f"Found {len(casting_entities)} SyncCasting entities")
    return casting_entities


def get_existing_ayon_entities(
    project_name: str,
) -> tuple[dict[str, dict], dict[str, dict]]:
    """Fetch existing AYON folders and tasks keyed by Kitsu id.

    Args:
        project_name: The AYON project to read.

    Returns:
        The folders and tasks dicts, each keyed by their stored kitsuId.
    """
    folders_by_kitsu_id = {
        kitsu_id: folder
        for folder in ayon_api.get_folders(
            project_name,
            fields={
                "id",
                "name",
                "label",
                "parentId",
                "folderType",
                "attrib",
                "data",
                "status",
            },
        )
        if (kitsu_id := (folder.get("data") or {}).get("kitsuId"))
    }
    tasks_by_kitsu_id = {
        kitsu_id: task
        for task in ayon_api.get_tasks(
            project_name,
            fields={
                "id",
                "name",
                "label",
                "folderId",
                "taskType",
                "status",
                "assignees",
                "data",
            },
        )
        if (kitsu_id := (task.get("data") or {}).get("kitsuId"))
    }
    return folders_by_kitsu_id, tasks_by_kitsu_id


def ensure_project_types(
    project_name: str, kitsu_project_id: str, settings: dict[str, Any]
) -> None:
    """Ensure the AYON project has the folder types, task types and statuses.

    Args:
        project_name: The AYON project to update.
        kitsu_project_id: The Kitsu project whose types are read.
        settings: Addon settings used to resolve short names, icons and states.
    """
    project = ayon_api.get_project(
        project_name, fields={"folderTypes", "taskTypes", "statuses"}
    )
    sync_info = settings.get("sync_settings", {}).get("default_sync_info", {})
    task_info_by_name = {
        info["name"].lower(): info
        for info in sync_info.get("default_task_info", [])
    }
    status_info_by_short = {
        info["short_name"]: info
        for info in sync_info.get("default_status_info", [])
    }

    folder_type_names = {ft["name"] for ft in project["folderTypes"]}
    folder_types = [
        {"name": name} | CONSTANT_KITSU_MODELS.get(name, {})
        for name in ("Asset", "Shot", "Sequence", "Episode", "Edit", "Concept")
        if name not in folder_type_names
    ]

    task_type_names = {tt["name"] for tt in project["taskTypes"]}
    task_types = []
    for kitsu_type in gazu.task.all_task_types_for_project(kitsu_project_id):
        if kitsu_type["name"] in task_type_names:
            continue
        info = task_info_by_name.get(kitsu_type["name"].lower(), {})
        task_types.append({
            "name": kitsu_type["name"],
            "shortName": (
                info.get("short_name")
                or kitsu_type.get("short_name")
                or kitsu_type["name"][:4]
            ),
            "icon": info.get("icon", "task_alt"),
        })

    status_names = {status["name"] for status in project["statuses"]}
    statuses = []
    for kitsu_status in gazu.task.all_task_statuses():
        if kitsu_status["name"] in status_names:
            continue
        info = status_info_by_short.get(kitsu_status.get("short_name", ""), {})
        statuses.append({
            "name": kitsu_status["name"],
            "shortName": (
                kitsu_status.get("short_name") or kitsu_status["name"][:4]
            ),
            "color": kitsu_status.get("color"),
            "state": info.get("state", "in_progress"),
            "icon": info.get("icon", "task_alt"),
        })

    if not (folder_types or task_types or statuses):
        return
    ayon_api.update_project(
        project_name,
        folder_types=project["folderTypes"] + folder_types,
        task_types=project["taskTypes"] + task_types,
        statuses=project["statuses"] + statuses,
    )


def get_folder_root(
    session: OperationsSession,
    project_name: str,
    folders_by_kitsu_id: dict[str, dict],
    name: str,
    kitsu_id: str,
) -> dict:
    """Return the root folder for a Kitsu type, creating it if needed.

    Args:
        session: Operations session to append the create operation to.
        project_name: The AYON project.
        folders_by_kitsu_id: Existing and pending folders keyed by kitsuId.
        name: The root folder name.
        kitsu_id: The kitsuId marker stored on the root folder.

    Returns:
        The root folder dict.
    """
    root = folders_by_kitsu_id.get(kitsu_id)
    if root is not None:
        return root

    name_label = create_name_and_label(name)
    folder_id = create_entity_id()
    session.create_folder(
        project_name,
        name=name_label["name"],
        label=name_label["label"],
        folder_id=folder_id,
        data={"kitsuId": kitsu_id},
    )
    root = {
        "id": folder_id,
        "name": name_label["name"],
        "label": name_label["label"],
        "parentId": None,
        "folderType": None,
        "attrib": {},
        "data": {"kitsuId": kitsu_id},
    }
    folders_by_kitsu_id[kitsu_id] = root
    return root


def get_folder_parent(
    session: OperationsSession,
    project_name: str,
    folders_by_kitsu_id: dict[str, dict],
    entity: dict[str, Any],
) -> Optional[dict]:
    """Resolve the AYON parent folder of a Kitsu entity.

    Creates the relevant root or asset-type folder operation when missing.

    Args:
        session: Operations session to append create operations to.
        project_name: The AYON project.
        folders_by_kitsu_id: Existing and pending folders keyed by kitsuId.
        entity: The Kitsu entity to resolve the parent of.

    Returns:
        The parent folder dict, or None when the parent is unknown.
    """
    if entity["type"] == "Asset":
        entity_type_id = entity["entity_type_id"]
        parent = folders_by_kitsu_id.get(entity_type_id)
        if parent is None:
            assets_root = get_folder_root(
                session, project_name, folders_by_kitsu_id, "Assets", "asset"
            )
            name_label = create_name_and_label(entity["asset_type_name"])
            folder_id = create_entity_id()
            session.create_folder(
                project_name,
                name=name_label["name"],
                label=name_label["label"],
                parent_id=assets_root["id"],
                folder_id=folder_id,
                data={"kitsuId": entity_type_id},
            )
            parent = {
                "id": folder_id,
                "name": name_label["name"],
                "label": name_label["label"],
                "parentId": assets_root["id"],
                "folderType": None,
                "attrib": {},
                "data": {"kitsuId": entity_type_id},
            }
            folders_by_kitsu_id[entity_type_id] = parent
        return parent

    parent_kitsu_id = entity.get("parent_id")
    if parent_kitsu_id is None:
        return get_folder_root(
            session,
            project_name,
            folders_by_kitsu_id,
            f"{entity['type']}s",
            entity["type"].lower(),
        )

    parent = folders_by_kitsu_id.get(parent_kitsu_id)
    if parent is None:
        logging.warning(
            f"Parent folder for {entity['type']} {entity['name']} not found."
            " Skipping."
        )
    return parent


def add_folder_operation(
    session: OperationsSession,
    project_name: str,
    folders_by_kitsu_id: dict[str, dict],
    entity: dict[str, Any],
) -> None:
    """Add a create or update folder operation for a Kitsu entity.

    Args:
        session: Operations session to append the operation to.
        project_name: The AYON project.
        folders_by_kitsu_id: Existing and pending folders keyed by kitsuId.
        entity: The Kitsu entity to sync.
    """
    name_label = create_name_and_label(entity["name"])
    data = dict(entity.get("data") or {})
    if entity.get("description"):
        data["description"] = entity["description"]

    existing = folders_by_kitsu_id.get(entity["id"])
    if existing is not None:
        data["frame_out"] = calculate_end_frame(entity, existing)
        changes = prepare_changes(
            existing,
            {
                "name": name_label["name"],
                "label": name_label["label"],
                "folderType": entity["type"],
                "attrib": parse_attrib(data),
            },
            "folder",
        )
        if changes:
            session.update_entity(
                project_name, "folder", existing["id"], changes
            )
        return

    parent = get_folder_parent(
        session, project_name, folders_by_kitsu_id, entity
    )
    if parent is None:
        return

    data["frame_out"] = calculate_end_frame(entity, parent)
    attrib = parse_attrib(data)
    folder_id = create_entity_id()
    session.create_folder(
        project_name,
        name=name_label["name"],
        label=name_label["label"],
        folder_type=entity["type"],
        parent_id=parent["id"],
        folder_id=folder_id,
        attrib=attrib,
        data={"kitsuId": entity["id"]},
    )
    folders_by_kitsu_id[entity["id"]] = {
        "id": folder_id,
        "name": name_label["name"],
        "label": name_label["label"],
        "parentId": parent["id"],
        "folderType": entity["type"],
        "attrib": attrib,
        "data": {"kitsuId": entity["id"]},
    }


def add_task_operation(
    session: OperationsSession,
    project_name: str,
    folders_by_kitsu_id: dict[str, dict],
    tasks_by_kitsu_id: dict[str, dict],
    entity: dict[str, Any],
) -> None:
    """Add a create or update task operation for a Kitsu task.

    Args:
        session: Operations session to append the operation to.
        project_name: The AYON project.
        folders_by_kitsu_id: Existing and pending folders keyed by kitsuId.
        tasks_by_kitsu_id: Existing and pending tasks keyed by kitsuId.
        entity: The Kitsu task to sync.
    """
    if "task_type_name" not in entity:
        logging.warning(f"Task type not found for {entity['name']}")
        return

    name_label = create_name_and_label(entity["name"])
    existing = tasks_by_kitsu_id.get(entity["id"])
    if existing is not None:
        changes = prepare_changes(
            existing,
            {
                "name": name_label["name"],
                "label": name_label["label"],
                "taskType": entity["task_type_name"],
                "status": entity["task_status_name"],
                "assignees": entity.get("assignees", []),
            },
            "task",
        )
        if changes:
            session.update_entity(
                project_name, "task", existing["id"], changes
            )
        return

    parent = folders_by_kitsu_id.get(entity.get("entity_id"))
    if parent is None:
        logging.warning(
            f"The type '{entity['name']}' isn't implemented yet."
            " Currently they aren't supported"
        )
        return

    task_id = create_entity_id()
    session.create_task(
        project_name,
        name=name_label["name"],
        label=name_label["label"],
        task_type=entity["task_type_name"],
        folder_id=parent["id"],
        status=entity["task_status_name"],
        assignees=entity.get("assignees"),
        data={"kitsuId": entity["id"]},
        task_id=task_id,
    )
    tasks_by_kitsu_id[entity["id"]] = {
        "id": task_id,
        "name": name_label["name"],
        "label": name_label["label"],
        "folderId": parent["id"],
        "taskType": entity["task_type_name"],
        "status": entity["task_status_name"],
        "assignees": entity.get("assignees", []),
        "data": {"kitsuId": entity["id"]},
    }


def project_full_sync(
    parent: "KitsuProcessor", kitsu_project_id: str, project_name: str
):
    """Sync all entities from a Kitsu project to an Ayon project.

    Args:
        parent (KitsuProcessor): The parent processor
        kitsu_project_id (str): The Kitsu project id
        project_name (str): The Ayon
    """
    start_time = time.time()
    logging.info(f"Syncing kitsu project {kitsu_project_id} to {project_name}")
    asset_types = get_asset_types(kitsu_project_id)
    task_statuses = get_statuses()
    task_types = get_task_types(kitsu_project_id)

    assets = get_assets(kitsu_project_id, asset_types)
    tasks = get_tasks(
        kitsu_project_id,
        task_types,
        task_statuses,
        get_persons_by_id(),
    )

    episodes = gazu.shot.all_episodes_for_project(kitsu_project_id)
    seqs = gazu.shot.all_sequences_for_project(kitsu_project_id)
    shots = gazu.shot.all_shots_for_project(kitsu_project_id)
    edits = gazu.edit.all_edits_for_project(kitsu_project_id)
    # Concepts were introduced at Kitsu/Zou v0.18.0.
    # If the user runs an older version if Kitsu, gazu.concept will
    #    throw an error.
    try:
        concepts = gazu.concept.all_concepts_for_project(kitsu_project_id)
    except Exception:
        concepts = []

    ensure_project_types(project_name, kitsu_project_id, parent.settings)

    folders_by_kitsu_id, tasks_by_kitsu_id = get_existing_ayon_entities(
        project_name
    )
    session = OperationsSession()
    for entity in episodes + seqs + shots + assets + concepts + edits:
        add_folder_operation(
            session, project_name, folders_by_kitsu_id, entity
        )
    for entity in tasks:
        add_task_operation(
            session,
            project_name,
            folders_by_kitsu_id,
            tasks_by_kitsu_id,
            entity,
        )
    ayon_api.send_background_batch_operations(
        project_name, session.to_data(), wait=True
    )

    sync_settings = parent.settings.get("sync_settings", {})
    push_entities: list[dict[str, Any]] = []
    if sync_settings.get("sync_users", {}).get("enabled", False):
        push_entities += get_persons_to_update(parent.entrypoint)
    if sync_settings.get("sync_casting", {}).get("enabled", False):
        push_entities += get_casting_links(shots, assets)
    for entity in push_entities:
        entity["ayon_server_url"] = ayon_api.get_base_url()
    if push_entities:
        ayon_api.post(
            f"{parent.entrypoint}/push",
            project_name=project_name,
            entities=push_entities,
        )

    # Re-parent assets whose type changed while the processor was offline
    move_folders_by_asset_type(project_name, assets)

    logging.info(
        f"Full Sync for project {project_name}"
        f" completed in {time.time() - start_time}s"
    )

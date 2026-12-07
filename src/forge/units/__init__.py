"""Domain specialist unit (`library/units/<domain>/`) management, tailoring, and playbooks."""

from forge.units.manager import (
    InstalledUnitRecord,
    UnitInstallReport,
    UnitManager,
    UnitSyncReport,
)
from forge.units.models import TeamPlaybookSpec, UnitManifest
from forge.units.playbook import (
    MAX_PLAYBOOK_TOKENS,
    PlaybookIndexEntry,
    TeamPlaybookRecord,
    collect_playbook_files,
    lookup_team_playbooks,
    parse_playbook_index,
    record_team_playbook,
    render_unit_playbook,
    summarize_unit_playbook,
)
from forge.units.registry import (
    ColdRegistry,
    RegistryUnitEntry,
    build_cold_registry,
    match_units_for_stack,
)
from forge.units.tailor import TailorReport, tailor_unit_skill

__all__ = [
    "ColdRegistry",
    "InstalledUnitRecord",
    "MAX_PLAYBOOK_TOKENS",
    "PlaybookIndexEntry",
    "RegistryUnitEntry",
    "TailorReport",
    "TeamPlaybookRecord",
    "TeamPlaybookSpec",
    "UnitInstallReport",
    "UnitManager",
    "UnitManifest",
    "UnitSyncReport",
    "build_cold_registry",
    "collect_playbook_files",
    "lookup_team_playbooks",
    "match_units_for_stack",
    "parse_playbook_index",
    "record_team_playbook",
    "render_unit_playbook",
    "summarize_unit_playbook",
    "tailor_unit_skill",
]

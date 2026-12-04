"""What to export: one `ExportTarget` per segment or custom report."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

ExportKind = Literal["segment", "report"]
EXPORT_KINDS: tuple[str, ...] = ("segment", "report")


@dataclass(frozen=True)
class ExportTarget:
    """One HubSpot export to request and download.

    Attributes:
        name: Internal name. The file is saved as `<name>.xlsx`.
        hubspot_name: Name HubSpot shows for the export in the exports table
            (the segment's or the report's name). Matching is exact.
        url: Page of the segment (`.../objectLists/<id>/filters`) or of the
            custom report (`.../advanced-builder/<portal>/report/<id>`).
        kind: "segment" uses "Exportar segmento"; "report" uses
            "Ações" -> "Exportar dados não resumidos" in XLSX.
    """

    name: str
    hubspot_name: str
    url: str
    kind: ExportKind = "segment"

    def __post_init__(self) -> None:
        if self.kind not in EXPORT_KINDS:
            raise ValueError(
                f"Invalid kind {self.kind!r} for {self.name!r}; use one of {EXPORT_KINDS}."
            )
        if not self.name or not self.hubspot_name or not self.url:
            raise ValueError(f"ExportTarget needs name, hubspot_name and url: {self!r}")


def targets_from_dict(reports: dict[str, dict], kind: ExportKind = "segment") -> list[ExportTarget]:
    """Build targets from the legacy config format.

    Args:
        reports: `{name: {"nome_hubspot": ..., "link_exportacao": ...}}`, the
            `dict_relatorios` of the old `injestao_playwright` service. An entry
            may carry its own "kind" to override `kind`.
        kind: Kind for entries that do not set one.
    """
    return [
        ExportTarget(
            name=name,
            hubspot_name=data["nome_hubspot"],
            url=data["link_exportacao"],
            kind=data.get("kind", kind),
        )
        for name, data in reports.items()
    ]


def check_unique(targets: list[ExportTarget]) -> None:
    """Raise if two targets share a name or a HubSpot name.

    Two targets with the same HubSpot name would compete for the same row of
    the exports table and one of them would download the other's file.
    """
    for attr in ("name", "hubspot_name"):
        seen: set[str] = set()
        for target in targets:
            value = getattr(target, attr)
            if value in seen:
                raise ValueError(f"Duplicate {attr} among targets: {value!r}")
            seen.add(value)

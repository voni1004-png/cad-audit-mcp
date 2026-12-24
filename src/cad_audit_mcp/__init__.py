"""cad-audit-mcp: deterministic DXF inspection, BOM takeoff and drawing QA."""

__version__ = "0.2.0"

from .deliver import auto_fix, boq_xlsx, qa_report_html
from .engine import audit, check_credits, extract_bom, inspect, render_preview
from .security import SecurityError

__all__ = ["__version__", "SecurityError", "inspect", "extract_bom", "audit", "render_preview", "check_credits",
           "auto_fix", "boq_xlsx", "qa_report_html"]

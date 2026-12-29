"""Keep unsupported trend-derived uncertainty out of effective analysis frames."""
from copy import deepcopy
from scripts import p_value_guard
from scripts.wald_interval import complete_ratio_row
from scripts.trend_ci_projection import retract_projection
from scripts.trend_ci_review import synchronize_selection

AUDIT_FIELDS = ('p_value_ci_ineligible_reason', 'p_value_ci_guard_version', 'p_value_ci_retraction', 'p_value_context')


def guard_row(original):
    row = deepcopy(original)
    changed = retract_projection(row)
    selection_changed = synchronize_selection(row)
    if changed or isinstance(row.get('p_value_ci_retraction'), dict):
        row.update(display_only=True, ui_display_only=True, policy_poolable=False,
                   display_only_reason=p_value_guard.REASON,
                   ui_display_reason=p_value_guard.REASON)
        return row
    return complete_ratio_row(row if selection_changed else deepcopy(original))


def guard_frame(frame):
    if frame is None or frame.empty:
        return frame
    import pandas as pd
    return pd.DataFrame([guard_row(row) for row in frame.to_dict(orient='records')], index=frame.index)

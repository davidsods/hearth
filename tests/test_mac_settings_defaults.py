"""Open the native Settings and workspace with fresh synthetic preferences."""

import pytest
import yaml

from test_hea506_mac_workspace import (
    ROOT,
    app_lock_driver,
    requires_swift,
    run_app_lock_settings_journey,
)


@requires_swift
@pytest.mark.timeout(325)
def test_hea828_settings_controls_show_by_default_and_app_lock_requires_opt_in(app_lock_driver, tmp_path):
    dataset = ROOT / "evals/features/hea828-settings-trust-default-on.yaml"
    case = yaml.safe_load(dataset.read_text())["cases"][0]
    run_app_lock_settings_journey(app_lock_driver, tmp_path, case, explicit_enable=False)

import pytest
from eduagents_api.security import assert_production_secrets
from eduagents_core.config import Settings


def test_production_faults_default_closed_and_dev_remains_explicitly_available():
    assert Settings(_env_file=None, app_env="prod").enable_fault_injection is False
    assert Settings(_env_file=None, app_env="dev").enable_fault_injection is True


@pytest.mark.parametrize("settings", [
    {"enable_fault_injection": True}, {"web_import_allow_private_hosts": True}, {"gateway_mode": "stub"},
    {"gateway_mode": "replay"}, {"gateway_mode": "record"},
])
def test_production_rejects_unapproved_debug_private_network_and_simulated_gateway(settings):
    values = {"gateway_mode": "live", **settings}
    with pytest.raises(RuntimeError):
        assert_production_secrets(Settings(_env_file=None, app_env="prod", jwt_secret="x" * 48, **values))

import inspect
import config
import server


def test_resolve_env_defaults():
    canonical, ns = config.resolve_env()
    assert canonical == "primary"
    assert ns == "airflow3-dev06"


def test_resolve_env_primary_aliases():
    for alias in ["primary", "primary_sandbox", "dev06", "dev", "airflow3-dev06"]:
        canonical, ns = config.resolve_env(alias)
        assert canonical == "primary"
        assert ns == "airflow3-dev06"
        # also test namespace arg
        c2, n2 = config.resolve_env(namespace=alias)
        assert c2 == "primary"
        assert n2 == "airflow3-dev06"


def test_resolve_env_uat1_aliases():
    for alias in ["uat1", "dev03", "dev01", "uat", "airflow3-dev03"]:
        canonical, ns = config.resolve_env(alias)
        assert canonical == "uat1"
        assert ns == "airflow3-dev03"
        # also test namespace arg
        c2, n2 = config.resolve_env(namespace=alias)
        assert c2 == "uat1"
        assert n2 == "airflow3-dev03"


def test_resolve_env_precedence():
    # When default env is present but explicit namespace given
    canonical, ns = config.resolve_env(env="primary", namespace="airflow3-dev03")
    assert canonical == "uat1"
    assert ns == "airflow3-dev03"

    # When explicit non-default env is given and different namespace
    canonical, ns = config.resolve_env(env="uat1", namespace="airflow3-dev06")
    # env was explicit and non-default, so it takes precedence over namespace
    assert canonical == "uat1"
    assert ns == "airflow3-dev03"


def test_resolve_env_custom():
    canonical, ns = config.resolve_env(namespace="custom-namespace")
    assert canonical == "custom-namespace"
    assert ns == "custom-namespace"

    c2, n2 = config.resolve_env(env="dev99")
    assert c2 == "dev99"
    assert n2 == "airflow3-dev99"


def test_environments_tool():
    res = server.environments()
    assert res["default_env"] == "primary"
    assert "primary" in res["environments"]
    assert "uat1" in res["environments"]
    assert res["environments"]["uat1"]["namespace"] == "airflow3-dev03"
    assert res["environments"]["primary"]["namespace"] == "airflow3-dev06"


def test_server_tools_have_env_parameter():
    env_tools = [
        server.dag_runs,
        server.dag_task_instances,
        server.dag_task_log,
        server.pod_status,
        server.trigger_dag,
        server.rerun_last_dag,
        server.open_airflow_ui_locally,
        server.sf_soql,
        server.snowflake_probe,
        server.snowflake_query,
        server.snowflake_dump_table,
        server.snowflake_describe,
    ]
    for fn in env_tools:
        sig = inspect.signature(fn)
        assert "env" in sig.parameters, f"Tool {fn.__name__} missing 'env' parameter"
        assert "namespace" in sig.parameters, f"Tool {fn.__name__} missing 'namespace' parameter"


if __name__ == "__main__":
    test_resolve_env_defaults()
    test_resolve_env_primary_aliases()
    test_resolve_env_uat1_aliases()
    test_resolve_env_precedence()
    test_resolve_env_custom()
    test_environments_tool()
    test_server_tools_have_env_parameter()
    print("ALL TESTS PASSED!")

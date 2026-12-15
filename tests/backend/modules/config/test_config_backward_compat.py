"""
测试 ConfigManager 在移除旧问数/OCR/FineReport 配置项后的向后兼容性。

验证目标：
1. 精简后的 config.yaml.example 可正常加载，且 FraudHunter 与 Spark JDBC 配置完整保留；
2. 生产环境既有 config.yaml 若仍保留旧问数/OCR/FineReport 节（openai / embedding /
   glm_ocr / vector_store / qdrant / tracing / disk_cache / metadata_sync / fine_report /
   fine_report_sync / browserless / llm / query_engine.{dir,service_type,duckdb_path}），
   ConfigManager 可平滑忽略并正常加载，不报错、也不自动创建旧 ./database 目录；
3. 环境中残留旧环境变量（如 TAOSHA_DUCKDB_PATH、OPENAI_API_KEY 等）时，Settings 正常忽略。
"""

from pathlib import Path
import sys
import textwrap

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[4]
_BACKEND_ROOT = _REPO_ROOT / "backend"
if str(_BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(_BACKEND_ROOT))


def _import_config_manager(monkeypatch, fallback_cfg: Path):
    """确保导入 utils.config 时不会因为缺少默认 config.yaml 失败。"""
    monkeypatch.setenv("TAOSHA_CONFIG_FILE", str(fallback_cfg))
    from utils.config import ConfigManager

    return ConfigManager


def test_load_slim_config_example_preserves_fraudhunter_and_spark(monkeypatch):
    example_cfg = _BACKEND_ROOT / "config" / "config.yaml.example"
    ConfigManager = _import_config_manager(monkeypatch, example_cfg)

    mgr = ConfigManager(str(example_cfg))
    s = mgr.get_settings()

    # 核心与反诈配置保留
    assert s.app_name == "淘沙分析平台"
    assert s.taosha_db_type == "mysql"
    assert s.fraudhunter_wide_table_offline_store == "postgresql"
    assert s.fraudhunter_duck_compute_mode == "local"
    assert s.dolphinscheduler_project_name == "淘沙分析平台"

    # 红线保护：query_engine.spark.* 与 jdbc_driver_jar 原地保留
    assert s.query_engine_spark_jdbc_driver_class == "org.apache.hive.jdbc.HiveDriver"
    assert s.query_engine_spark_jdbc_url == "jdbc:hive2://127.0.0.1:10000"
    assert s.query_engine_spark_user_name == "abc"
    assert len(s.query_engine_jdbc_driver_jar_list) == 3

    # 已移除的旧属性不应再暴露在 Settings 上
    for removed_attr in (
        "database_dir",
        "duckdb_path",
        "query_engine_type",
        "openai_api_key",
        "qdrant_url",
        "glm_ocr_base_url",
        "fine_report_login_url",
        "metadata_sync_enabled",
        "langfuse_public_key",
        "disk_cache_path",
        "scheduler_metadata_sync_interval",
        "scheduler_fine_report_sync_interval",
        "scheduler_vector_training_interval",
    ):
        assert not hasattr(s, removed_attr), f"意外残留配置属性: {removed_attr}"


def test_legacy_production_config_sections_are_smoothly_ignored(tmp_path, monkeypatch):
    legacy_db_dir = tmp_path / "should_not_be_created_db_dir"
    legacy_cfg = tmp_path / "legacy_prod_config.yaml"
    legacy_cfg.write_text(
        textwrap.dedent(
            f"""
            app:
              name: "淘沙生产环境"
              version: "1.0.0"
              debug: false
              workers: 4

            secret_key: "prod-secret"

            database:
              dir: "{legacy_db_dir}"
              duckdb_path: "{legacy_db_dir}/taosha.duckdb"

            query_engine:
              dir: "{legacy_db_dir}"
              service_type: "duckdb"
              duckdb_path: "{legacy_db_dir}/taosha.duckdb"
              spark:
                jdbc_driver_class: "org.apache.hive.jdbc.HiveDriver"
                jdbc_url: "jdbc:hive2://10.0.0.1:10000"
                user_name: "prod_spark"
                password: "secret"
              jdbc_driver_jar:
                - /opt/jars/hive-jdbc.jar

            openai:
              api_key: "sk-legacy"
              base_url: "https://legacy.openai/v1"
              model: "gpt-4"
              temperature: 0.2

            embedding:
              type: "localai"
              base_url: "http://localhost:8080/v1"
              model: "qwen3-embedding-0.6b"

            glm_ocr:
              api_key: "ocr-key"
              base_url: "http://localhost:8000"
              timeout: 120

            vector_store:
              collection_name: "taosha_knowledge"
              qdrant:
                url: "http://localhost:6333"
                api_key: "qdrant-key"

            tracing:
              tracing_type: "langfuse"
              langfuse_host: "http://localhost:4000"
              langfuse_public_key: "pk"
              langfuse_secret_key: "sk"

            disk_cache:
              path: ./cache

            browserless:
              url: "ws://localhost:3001"

            llm:
              temperature: 0.5

            metadata_sync:
              enabled: true
              source_db:
                host: "10.0.0.2"

            fine_report:
              login_url: "http://10.0.0.3:8075/login"
              disable_browser_init: true

            fine_report_sync:
              enabled: true

            fraudhunter:
              wide_table:
                offline_store: "both"
                read_backend: "duckdb"
              duck_compute:
                mode: "remote"
                endpoint: "http://127.0.0.1:9495"

            scheduler:
              offline_wide_table_sync: 3600
              model_runner_interval: 120
              metadata_sync_interval: 28800
              fine_report_sync_interval: 28800
              vector_training_interval: 28800
              vector_training_max_docs_per_type: 5
              postgres_data_cleanup_cron: "0 3 * * *"
            """
        ).strip(),
        encoding="utf-8",
    )

    # 模拟线上残留旧环境变量
    monkeypatch.setenv("TAOSHA_DUCKDB_PATH", str(legacy_db_dir / "env.duckdb"))
    monkeypatch.setenv("TAOSHA_CACHE_TTL", "3600")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-legacy")
    monkeypatch.setenv("QDRANT_URL", "http://localhost:6333")

    ConfigManager = _import_config_manager(monkeypatch, legacy_cfg)
    mgr = ConfigManager(str(legacy_cfg))
    s = mgr.get_settings()

    assert s.app_name == "淘沙生产环境"
    assert s.workers == 4
    assert s.query_engine_spark_jdbc_url == "jdbc:hive2://10.0.0.1:10000"
    assert s.query_engine_spark_user_name == "prod_spark"
    assert s.query_engine_jdbc_driver_jar_list == ["/opt/jars/hive-jdbc.jar"]
    assert s.fraudhunter_wide_table_offline_store == "both"
    assert s.fraudhunter_wide_table_read_backend == "duckdb"
    assert s.fraudhunter_duck_compute_mode == "remote"
    assert s.scheduler_offline_wide_table_sync == 3600
    assert s.scheduler_model_runner_interval == 120

    # 不应再自动创建已废弃的 database_dir
    assert not legacy_db_dir.exists()

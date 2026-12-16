"""Python manifest facts must work for PEP 621 without changing legacy inputs."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import wrap_m2s
from preprocessor.static_analyzer import analyze_project_config, tag_file


def test_pyproject_preserves_runtime_constraints_optional_groups_and_sources(tmp_path):
    (tmp_path / "pyproject.toml").write_text('''
[project]
name = "example-ml"
requires-python = ">=3.12,<4"
dependencies = ["fastapi>=0.95,<1", "uvicorn[standard]>=0.22", "numpy==2.4; python_version >= '3.12'", "codec @ https://example.org/codec.whl"]
[project.optional-dependencies]
cpu = ["onnxruntime>=1.23,<2"]
cuda = ["onnxruntime-gpu>=1.23,<2"]
[tool.uv.sources]
codec = {git = "https://example.org/codec.git", rev = "abc123"}
''', encoding="utf-8")
    config = analyze_project_config(tmp_path)
    assert config.get("python_dependencies") == [
        {"name": "fastapi", "version": ">=0.95,<1"},
        {"name": "uvicorn[standard]", "version": ">=0.22"},
        {"name": "numpy", "version": "==2.4; python_version >= '3.12'"},
        {"name": "codec", "version": "@ https://example.org/codec.whl"},
    ]
    project = config["python_project"]
    assert project["requires_python"] == ">=3.12,<4"
    assert project["optional_dependencies"]["cpu"] == ["onnxruntime>=1.23,<2"]
    assert project["dependency_sources"]["codec"]["rev"] == "abc123"
    assert not any("gpu" in dep["name"] for dep in config["python_dependencies"])


def test_requirements_results_keep_precedence_and_format(tmp_path):
    (tmp_path / "requirements.txt").write_text("Flask==3.0.0\nboto3>=1.34\nrequests\n", encoding="utf-8")
    expected = [{"name": "Flask", "version": "3.0.0"}, {"name": "boto3", "version": ">=1.34"}, {"name": "requests", "version": None}]
    assert analyze_project_config(tmp_path)["python_dependencies"] == expected
    (tmp_path / "pyproject.toml").write_text('[project]\ndependencies = ["fastapi>=0.95"]', encoding="utf-8")
    config = analyze_project_config(tmp_path)
    assert config["python_dependencies"] == expected
    assert config["python_project"]["dependencies"] == ["fastapi>=0.95"]


def test_invalid_or_tool_only_pyproject_does_not_invent_dependencies(tmp_path):
    for source in ('[project', '[tool.ruff]\nline-length = 100'):
        (tmp_path / "pyproject.toml").write_text(source, encoding="utf-8")
        assert "python_dependencies" not in analyze_project_config(tmp_path)


def test_python_special_methods_are_not_dynamodb_calls():
    assert "DynamoDB" not in tag_file("value = cache.__getitem__(key)", "models.py")
    assert "DynamoDB" not in tag_file("class A:\n    def __getitem__(self, key): return key", "models.py")
    assert "DynamoDB" in tag_file("client.getItem(params)", "data.js")
    assert "DynamoDB" in tag_file("db = boto3.resource('dynamodb')", "data.py")


def test_sdk_v3_commands_from_local_wrappers_keep_dynamodb_tags():
    for operation in ("GetItemCommand", "PutItemCommand", "UpdateItemCommand", "DeleteItemCommand", "BatchWriteItemCommand"):
        assert "DynamoDB" in tag_file(f"import {{ {operation} }} from './sdk'; client.send(new {operation}(input));", "data.js")

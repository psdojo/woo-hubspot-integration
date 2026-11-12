import argparse
import json
import subprocess
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / ".run-state.env"
WEBHOOK_URL = "http://middleware:3000/webhooks/woocommerce"
QUEUE_HOOK = "woocommerce_deliver_webhook_async"


class CaseStudyError(RuntimeError):
    pass


def load_env_file(path):
    if not path.is_file():
        raise CaseStudyError(f"Environment file not found: {path}")

    env = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue

        if line.startswith("export "):
            line = line[7:].lstrip()

        key, sep, value = line.partition("=")
        if not sep:
            continue

        value = value.strip()
        if value[:1] in ("'", '"') and value.endswith(value[0]):
            value = value[1:-1]
        else:
            value = value.split(" #", 1)[0].rstrip()

        env[key.strip()] = value

    return env


def docker_compose(
    env_file, env, project, *args, input_data=None, check=True, timeout=600
):
    command = [
        "docker",
        "compose",
        "--env-file",
        str(env_file),
        "-p",
        str(project),
        *map(str, args),
    ]

    result = subprocess.run(
        command,
        cwd=ROOT,
        env=env,
        input=input_data,
        capture_output=True,
        text=True,
        timeout=timeout,
    )

    if check and result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise CaseStudyError(
            f"Compose command failed ({result.returncode}): "
            f"{' '.join(map(str, args[:3]))}" + (f"\n{detail}" if detail else "")
        )

    return result.stdout.strip()


def wp(env_file, env, project, *args, check=True):
    return docker_compose(
        env_file,
        env,
        project,
        "run",
        "--rm",
        "-T",
        "-e",
        f"WEBHOOK_URL={WEBHOOK_URL}",
        "wpcli",
        "wp",
        *args,
        check=check,
        timeout=120,
    )


class Checkpoint:
    def __init__(self, path=".checkpoint.json"):
        self.path = Path(path)
        self.data = (
            json.loads(self.path.read_text())
            if self.path.exists()
            else {"completed_stages": [], "state": {}}
        )

    def is_done(self, stage):
        return stage in self.data["completed_stages"]

    def get(self, key, default=None):
        return self.data["state"].get(key, default)

    def save_stage(self, stage, **kwargs):
        if stage not in self.data["completed_stages"]:
            self.data["completed_stages"].append(stage)

        self.data["state"].update(kwargs)

        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2))
        tmp.replace(self.path)

    def clear(self):
        self.path.unlink(missing_ok=True)
        self.data = {"completed_stages": [], "state": {}}


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env")
    parser.add_argument("--reset", action="store_true")
    return parser.parse_args()


def create_namespace():
    return f"run-{datetime.now():%Y%m%d-%H%M%S}-{__import__('os').getpid()}"


def init_run_context():
    args = parse_args()
    checkpoint = Checkpoint()
    env_file = args.env_file.resolve()
    env = load_env_file(env_file)
    namespace = checkpoint.get("namespace")

    if args.reset:
        if namespace:
            docker_compose(
                env_file,
                env,
                namespace,
                "down",
                "--volumes",
                "--remove-orphans",
                check=False,
            )
        STATE_FILE.unlink(missing_ok=True)
        namespace = None

    if not namespace:
        checkpoint.clear()
        namespace = create_namespace()
        checkpoint.save_stage("init", namespace=namespace)
    else:
        print(f"==> Resuming run: {namespace}")

    STATE_FILE.write_text(f"RUN_NAMESPACE={namespace}\n")
    return env_file, env, namespace, checkpoint


def upsert_webhook(env_file, env, namespace, name, topic, secret):
    webhooks = json.loads(
        wp(
            env_file,
            env,
            namespace,
            "--user=1",
            "wc",
            "webhook",
            "list",
            "--format=json",
        )
    )

    matches = [w for w in webhooks if w["name"] == name]

    if len(matches) > 1:
        raise CaseStudyError(f"Duplicate webhooks found: {name}")

    if matches:
        webhook = matches[0]
        webhook_id = str(webhook["id"])

        if webhook["delivery_url"] != WEBHOOK_URL:
            raise CaseStudyError(f"Unexpected delivery URL for webhook {webhook_id}")

        wp(
            env_file,
            env,
            namespace,
            "--user=1",
            "wc",
            "webhook",
            "update",
            webhook_id,
            f"--name={name}",
            f"--topic={topic}",
            "--status=active",
            f"--secret={secret}",
        )
        return webhook_id

    webhook_id = wp(
        env_file,
        env,
        namespace,
        "--user=1",
        "wc",
        "webhook",
        "create",
        f"--name={name}",
        "--status=active",
        f"--topic={topic}",
        f"--delivery_url={WEBHOOK_URL}",
        f"--secret={secret}",
        "--porcelain",
    ).strip()

    if not webhook_id.isdigit():
        raise CaseStudyError(f"Invalid webhook ID: {webhook_id}")

    return webhook_id

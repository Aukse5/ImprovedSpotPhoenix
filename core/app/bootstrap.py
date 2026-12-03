from .celery_app import app


def main() -> None:
    app.send_task("tasks.deploy_vm")
    print("VM kūrimo užduotis perduota „Deployer“ submoduliui")


if __name__ == "__main__":
    main()

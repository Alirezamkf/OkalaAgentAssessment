# Docker Startup Script

## Purpose

This script loads the pre-downloaded `node:22-alpine` Docker image from the local TAR archive before building and starting the project.

It prevents Docker from needing to download this base image from Docker Hub on every team member's machine.

## Requirements

- Docker Desktop must be installed and running.
- The repository must be cloned.
- The following file must exist:

```text
docker-images/node-22-alpine.tar
```

## Usage

Open Terminal or PowerShell in the root directory of the project and run:

```powershell
.\scripts\start-docker.ps1
```

The script automatically:

1. Loads `node:22-alpine` from the local TAR archive.
2. Builds and starts the Docker Compose services.

## Important Note

Loading the Docker image locally avoids downloading the Node base image from Docker Hub. However, building the frontend still requires an internet connection to download npm dependencies.

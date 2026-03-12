#!/bin/bash
# Build the SMT-LLM Docker container with proper host-user permissions.
# Run this script on the HOST machine (not inside a container).

set -e

CURRENT_USER=$(whoami)
CURRENT_UID=$(id -u)
CURRENT_GID=$(id -g)

# Detect Docker socket GID (macOS vs Linux)
if [ -S /var/run/docker.sock ]; then
    if [[ "$OSTYPE" == "darwin"* ]]; then
        DOCKER_SOCKET_GID=$(stat -f '%g' /var/run/docker.sock)
    else
        DOCKER_SOCKET_GID=$(stat -c '%g' /var/run/docker.sock)
    fi
    echo "Docker socket GID: $DOCKER_SOCKET_GID"
else
    echo "Warning: /var/run/docker.sock not found – using default GID 999"
    DOCKER_SOCKET_GID=999
fi

echo "Building SMT-LLM Docker image…"
docker build \
    --build-arg UNAME="$CURRENT_USER" \
    --build-arg UID="$CURRENT_UID"    \
    --build-arg GID="$CURRENT_GID"    \
    --build-arg DOCKER_GID="$DOCKER_SOCKET_GID" \
    -t smt-llm:latest \
    .

if [ $? -ne 0 ]; then
    echo "Build failed!"
    exit 1
fi

echo ""
echo "Build successful!"
echo ""
echo "Run a single snippet (inside the container):"
echo "  docker run -it --rm \\"
echo "    -v /var/run/docker.sock:/var/run/docker.sock:rw \\"
echo "    -v \$(pwd)/../../hard-gists:/gists:rw \\"
echo "    smt-llm:latest bash -c \\"
echo "    \"python test_executor.py -f /gists/<gist_dir>/snippet.py -m gemma2 -l 5\""
echo ""
echo "Run the full batch (inside the container):"
echo "  docker run -it --rm \\"
echo "    -v /var/run/docker.sock:/var/run/docker.sock:rw \\"
echo "    -v \$(pwd)/../../hard-gists:/gists:rw \\"
echo "    -v \$(pwd)/results:/app/results:rw \\"
echo "    smt-llm:latest bash -c \\"
echo "    \"python run_batch.py -d /gists -o results/smt-llm-results.csv\""
echo ""

FROM python:3.11

ARG UNAME=appuser
ARG UID=1000
ARG GID=1000
ARG DOCKER_GID=999

# Install gosu for privilege dropping
RUN apt-get update && apt-get install -y gosu curl && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL https://download.docker.com/linux/static/stable/aarch64/docker-27.5.1.tgz | tar zx && \
    mv docker/docker /usr/local/bin/ && \
    rm -rf docker && \
    mkdir -p /usr/local/lib/docker/cli-plugins && \
    curl -fsSL https://github.com/docker/buildx/releases/download/v0.21.2/buildx-v0.21.2.linux-arm64 -o /usr/local/lib/docker/cli-plugins/docker-buildx && \
    chmod +x /usr/local/lib/docker/cli-plugins/docker-buildx

# Create user group and user
RUN groupadd -g $GID -o $UNAME && \
    useradd -m -u $UID -g $GID -o -s /bin/bash $UNAME

ENV UNAME=$UNAME

# Install Python dependencies (available to all users)
RUN python -m pip install --upgrade pip && \
    pip install requests==2.31.0         && \
    pip install docker==7.1.0            && \
    pip install pyyaml==6.0.1            && \
    pip install packaging==24.0          && \
    pip install z3-solver==4.12.4.0      && \
    pip install pypi-json==0.4.0         && \
    pip install python-dateutil==2.9.0.post0 && \
    pip install ollama==0.2.0            && \
    pip install langchain==0.2.1         && \
    pip install langchain-openai==0.1.9  && \
    pip install langchain-community==0.2.1 && \
    pip install load-dotenv==0.1.0       && \
    pip install jsonschema==4.22.0       && \
    pip install vermin==1.8.0

# Create app directory
RUN mkdir -p /app && chown $UID:$GID /app

# Copy entrypoint
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

# Copy application code
COPY . /app
RUN chown -R $UID:$GID /app

WORKDIR /app

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["tail", "-f", "/dev/null"]

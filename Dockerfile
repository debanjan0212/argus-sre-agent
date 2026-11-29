FROM python:3.15-slim
# kubectl is checked against the checksum Kubernetes publishes next to it, so a tampered or
# truncated download fails the build instead of ending up in the image.
# apt-get upgrade picks up Debian security fixes published after the base image was built.
RUN apt-get update && apt-get upgrade -y --no-install-recommends \
 && apt-get install -y --no-install-recommends curl git ca-certificates \
 && base="https://dl.k8s.io/release/$(curl -fsSL https://dl.k8s.io/release/stable.txt)/bin/linux/$(dpkg --print-architecture)" \
 && curl -fsSL -o /usr/local/bin/kubectl "$base/kubectl" \
 && echo "$(curl -fsSL "$base/kubectl.sha256")  /usr/local/bin/kubectl" | sha256sum -c - \
 && chmod +x /usr/local/bin/kubectl && apt-get purge -y --auto-remove curl && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml README.md ./
COPY argus ./argus
# pip is only needed to install. Removing it also removes the old urllib3, msgpack and setuptools it vendors.
RUN pip install --no-cache-dir . && pip uninstall -y pip
USER 10001
# ARGUS_HOST=0.0.0.0 so the Service can reach the webhook; it then requires ARGUS_WEBHOOK_TOKEN
ENV PYTHONUNBUFFERED=1 HOME=/tmp ARGUS_HOST=0.0.0.0
EXPOSE 8080
CMD ["argus", "serve"]

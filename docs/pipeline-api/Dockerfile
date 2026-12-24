FROM registry.access.redhat.com/ubi9/python-312:9.6
USER 0
ARG HELM_VERSION=v3.19.4
RUN dnf install -y make tar gzip && dnf clean all && \
    case "$(uname -m)" in x86_64) arch=amd64 ;; aarch64) arch=arm64 ;; *) exit 1 ;; esac && \
    cd /tmp && file="helm-${HELM_VERSION}-linux-${arch}.tar.gz" && \
    curl -fsSLO "https://get.helm.sh/${file}" && curl -fsSLO "https://get.helm.sh/${file}.sha256sum" && \
    sha256sum -c "${file}.sha256sum" && tar -xzf "$file" && \
    install -m 0755 "linux-${arch}/helm" /usr/local/bin/helm && \
    rm -rf "$file" "${file}.sha256sum" "linux-${arch}"
RUN pip install --no-cache-dir flask gunicorn pyyaml pytest requests
WORKDIR /app
COPY app.py authoring_client.py draft_author.py order_client.py quickstart_contracts.py release_handoff.py scaffold.py verify_lab.py verify_inventory.py ./
COPY rollout-release/ ./rollout-release/
COPY stock-release/ ./stock-release/
COPY stock-audit-release/ ./stock-audit-release/
COPY factory/ ./factory/
COPY releases/ ./releases/
# Binary build input may be staged under a restrictive umask.
RUN chmod -R a+rX /app && test -s factory/scripts/init_repo.py && test -d factory/templates/skeleton
USER 1001
EXPOSE 8080
CMD ["gunicorn", "-w", "1", "-b", "0.0.0.0:8080", "app:app", "--timeout", "120"]

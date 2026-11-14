# docker build -f proxies/ovpn-relay/Dockerfile -t saeka-ovpn-relay .
# gateway.py :$PORT (101 on any Upgrade) -> OpenVPN VM (OVPN_UPSTREAM_HOST:PORT)
FROM debian:bookworm-slim

ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 openssl ca-certificates \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

COPY proxies/common/gateway.py /opt/gateway.py
COPY proxies/common/cert_server.py /opt/cert_server.py
COPY panel/server.py panel/index.html /opt/panel/
COPY proxies/ovpn-relay/entrypoint.sh /entrypoint.sh
ENV PANEL_ENGINE=ovpn

RUN chmod +x /entrypoint.sh

EXPOSE 8080
ENTRYPOINT ["/entrypoint.sh"]

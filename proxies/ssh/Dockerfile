# docker build -f proxies/ssh/Dockerfile -t IMAGE .
# gateway.py :$PORT (101 on any Upgrade) -> Dropbear :2200 (user/password)
# badvpn-udpgw :7300 carries UDP through the SSH tunnel.
# Optional: /saeka-ovpn -> OpenVPN VM (OVPN_UPSTREAM_HOST), same gateway
# Optional: /cert -> cert_server :2224 (login = SSH_USERS) serves the .ovpn
FROM debian:bookworm-slim
ARG DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
        dropbear-bin python3 openssl cmake build-essential git ca-certificates \
    && git clone --depth 1 https://github.com/ambrop72/badvpn.git /tmp/badvpn \
    && mkdir /tmp/badvpn/build && cd /tmp/badvpn/build \
    && cmake .. -DBUILD_NOTHING_BY_DEFAULT=1 -DBUILD_UDPGW=1 \
    && make -j"$(nproc)" install \
    && cd / && rm -rf /tmp/badvpn \
    && apt-get purge -y cmake build-essential git \
    && apt-get autoremove -y \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

# Tunnel-only accounts use /bin/false; Dropbear refuses shells missing from /etc/shells.
RUN mkdir -p /etc/dropbear \
    && (grep -qx '/bin/false' /etc/shells || echo '/bin/false' >> /etc/shells) \
    && dropbearkey -t ed25519 -f /etc/dropbear/dropbear_ed25519_host_key \
    && dropbearkey -t ecdsa -s 256 -f /etc/dropbear/dropbear_ecdsa_host_key \
    && dropbearkey -t rsa -s 2048 -f /etc/dropbear/dropbear_rsa_host_key

COPY proxies/ssh/banner.txt /etc/dropbear/banner.txt
COPY proxies/common/gateway.py /opt/gateway.py
COPY proxies/common/cert_server.py /opt/cert_server.py
COPY panel/server.py panel/index.html /opt/panel/
COPY proxies/ssh/entrypoint.sh /entrypoint.sh
ENV PANEL_ENGINE=ssh
RUN chmod +x /entrypoint.sh

EXPOSE 8080
ENTRYPOINT ["/entrypoint.sh"]

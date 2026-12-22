FROM eclipse-temurin:17-jre-jammy

ENV DEBIAN_FRONTEND=noninteractive \
    PORT=10000 \
    DATA_DIR=/data \
    PYTHONUNBUFFERED=1 \
    HF_HUB_DISABLE_XET=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-pip curl ca-certificates \
 && pip3 install --no-cache-dir "huggingface_hub==2.8.0" \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/freecraft

# Paper 1.12.2 build 1620 + Eaglercraft WebSocket stack (all pinned).
RUN curl -fsSL -o paper.jar "https://fill-data.papermc.io/v1/objects/3a2041807f492dcdc34ebb324a287414946e3e05ec3df6fd03f5b5f7d9afc210/paper-1.12.2-1620.jar" \
 && mkdir -p plugins \
 && curl -fsSL -o plugins/EaglerXServer.jar "https://github.com/lax1dude/eaglerxserver/releases/download/v1.1.1/EaglerXServer.jar" \
 && curl -fsSL -o plugins/EaglerWeb.jar "https://github.com/lax1dude/eaglerxserver/releases/download/v1.1.1/EaglerWeb.jar" \
 && curl -fsSL -o plugins/ViaVersion.jar "https://github.com/ViaVersion/ViaVersion/releases/download/5.13.2/ViaVersion-5.13.2.jar" \
 && curl -fsSL -o plugins/ViaBackwards.jar "https://github.com/ViaVersion/ViaBackwards/releases/download/5.13.2/ViaBackwards-5.13.2.jar" \
 && curl -fsSL -o plugins/ViaRewind.jar "https://github.com/ViaVersion/ViaRewind/releases/download/4.2.1/ViaRewind-4.2.1.jar" \
 # pre-patch Paperclip here so boots on a 0.1 CPU free instance are fast
 && java -Xmx320M -Dpaperclip.patchonly=true -jar paper.jar \
 && rm -rf logs

COPY docker/backup.py docker/gateway.py docker/entrypoint.sh docker/index.html docker/server-icon.png /opt/freecraft/
COPY docker/config/EaglercraftXServer /opt/freecraft/config/EaglercraftXServer
COPY docker/config/log4j2.xml /opt/freecraft/config/log4j2.xml
RUN chmod +x /opt/freecraft/entrypoint.sh /opt/freecraft/backup.py /opt/freecraft/gateway.py

EXPOSE 10000
ENTRYPOINT ["/opt/freecraft/entrypoint.sh"]

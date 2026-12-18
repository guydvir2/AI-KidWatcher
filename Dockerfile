FROM node:22-trixie-slim
WORKDIR /app
ENV NODE_ENV=production DATA_DIR=/data PORT=8099 TZ=Asia/Jerusalem PYTHON=/opt/venv/bin/python

# iPhone source: usbmuxd (one-time USB pairing) + Python tools for Wi-Fi backup and decryption.
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-venv usbmuxd tzdata procps wget ca-certificates \
 && rm -rf /var/lib/apt/lists/*
COPY ios/requirements.txt ios/requirements.txt
RUN python3 -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir -r ios/requirements.txt

COPY package.json package-lock.json ./
RUN npm ci --omit=dev && npm cache clean --force
COPY src ./src
COPY static ./static
COPY ios/kg_ios.py ios/kg_ios.py
COPY rules.yml ./
RUN mkdir -p /data /var/lib/lockdown
# Runs as root: usbmuxd needs raw USB access for the one-time pairing.
EXPOSE 8099
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s CMD wget -qO- http://127.0.0.1:8099/health || exit 1
CMD ["node", "src/index.js"]

FROM node:22-alpine
WORKDIR /app
ENV NODE_ENV=production DATA_DIR=/data PORT=8099
COPY package.json package-lock.json ./
RUN npm ci --omit=dev && npm cache clean --force
COPY src ./src
COPY static ./static
COPY rules.yml ./
RUN mkdir -p /data && chown node:node /data
USER node
EXPOSE 8099
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s CMD wget -qO- http://127.0.0.1:8099/health || exit 1
CMD ["node", "src/index.js"]

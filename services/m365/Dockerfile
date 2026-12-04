# Microsoft 365 MCP server (Softeria, MIT), installed from the npm release like the project's own
# Dockerfile.ghcr does. Pinned: a new version may add tools or permissions.
FROM node:24-alpine
ARG VERSION=0.196.1
ENV NODE_ENV=production
# --ignore-scripts: keytar (optional, native) has no musl build; HTTP mode keeps no tokens anyway
RUN npm i -g --ignore-scripts "@softeria/ms-365-mcp-server@${VERSION}" && npm cache clean --force
USER node
ENTRYPOINT ["ms-365-mcp-server"]

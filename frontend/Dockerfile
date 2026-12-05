FROM node:22-slim

WORKDIR /app
# Run as the unprivileged "node" user that ships with the image, not root.
RUN chown node:node /app
USER node

COPY --chown=node:node package*.json ./
RUN npm ci

COPY --chown=node:node . .
# Client and next.config rewrites are resolved at build time; bake production URLs in Coolify/compose.
ARG NEXT_PUBLIC_API_URL=http://localhost:8001
ARG SIAMSIL_API_URL=${NEXT_PUBLIC_API_URL}
ARG SIAMSIL_SITE_URL=
ENV NEXT_PUBLIC_API_URL=${NEXT_PUBLIC_API_URL}
ENV SIAMSIL_API_URL=${SIAMSIL_API_URL}
ENV SIAMSIL_SITE_URL=${SIAMSIL_SITE_URL}
RUN npm run build

EXPOSE 3002
# Bind 0.0.0.0 so Coolify/Traefik can reach the process (not only 127.0.0.1).
CMD ["npm", "run", "start"]

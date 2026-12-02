# Caddy with DNS providers for Let's Encrypt's DNS-01 challenge: certificates
# for servers that are not reachable from the internet (no open ports needed).
# Built once by Formica when the access "Let's Encrypt über DNS" is chosen.
ARG CADDY_VERSION=2
FROM caddy:${CADDY_VERSION}-builder AS build
RUN xcaddy build \
    --with github.com/caddy-dns/hetzner/v2@v2.0.1
FROM caddy:${CADDY_VERSION}
COPY --from=build /usr/bin/caddy /usr/bin/caddy

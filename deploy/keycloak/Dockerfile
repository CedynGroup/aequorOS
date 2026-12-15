# AequorOS identity: Keycloak with the AequorOS sign-in screens and emails built in.
#
# Built by Coolify from this directory (base directory /deploy/keycloak); see
# docker-compose.keycloak.yml. The build stage bakes the build-time options into an
# optimised server, so the container starts with `kc.sh start --optimized`.

FROM quay.io/keycloak/keycloak:26.8.2 AS build

# Build-time options. Everything else (hostname, proxy headers, database URL and
# credentials) is a runtime option set by the compose file.
ENV KC_DB=postgres \
    KC_HEALTH_ENABLED=true

COPY --chown=1000:0 theme/aequoros /opt/keycloak/themes/aequoros
RUN /opt/keycloak/bin/kc.sh build


FROM quay.io/keycloak/keycloak:26.8.2

COPY --from=build /opt/keycloak/ /opt/keycloak/

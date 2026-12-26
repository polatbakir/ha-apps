# Official Shairport Sync image: AirPlay 2 with nqptp, built --with-pulseaudio --with-convolution.
# BUILD_FROM is passed by the Supervisor but not used: this app pins its own base image.
ARG BUILD_FROM
FROM mikebrady/shairport-sync:5.6.3

RUN apk add --no-cache python3 py3-numpy py3-pillow pulseaudio-utils

COPY rootfs /
RUN chmod +x /opt/airplay-eq/start.sh

ENTRYPOINT ["/opt/airplay-eq/start.sh"]

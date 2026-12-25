# A stand-in for an Echo Show 5 with LineageOS: real network, real MAC address, real iptables, the adb protocol, and WallPanel's side of MQTT.
FROM ubuntu:26.04
RUN apt-get update -q && apt-get install -y -q --no-install-recommends python3 iptables iproute2 procps sysvinit-utils curl mosquitto-clients >/dev/null && rm -rf /var/lib/apt/lists/*
COPY adbd.py wallpanel.py start.sh /opt/echo/
COPY android/ /usr/local/bin/
RUN chmod 755 /opt/echo/start.sh /usr/local/bin/* && mkdir -p /data/local/tmp
CMD ["/opt/echo/start.sh"]

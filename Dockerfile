# ClusterScope is Python standard library only: nothing is pip-installed.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/opt/clusterscope
COPY clusterscope /opt/clusterscope/clusterscope
COPY examples /work/examples
WORKDIR /work

# Runs as an unprivileged user; docker-compose.yml maps it to your UID so bundles you
# mount at /work/bundles stay yours.
USER 1000:1000
ENTRYPOINT ["python3", "-m", "clusterscope"]
CMD ["--help"]

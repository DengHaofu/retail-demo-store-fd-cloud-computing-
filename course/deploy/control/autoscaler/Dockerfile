ARG BASE_IMAGE
FROM ${BASE_IMAGE}
WORKDIR /app
COPY app/ /app/
USER 65532:65532
CMD ["python", "-B", "-m", "autoscaler.main", "start", "--config", "/etc/autoscaler/config.json"]

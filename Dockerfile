FROM nginx:alpine

RUN apk add --no-cache python3

COPY nginx/default.conf /etc/nginx/conf.d/default.conf
COPY qr_sync.py /app/qr_sync.py

ENV PYTHONDONTWRITEBYTECODE=1 \
    QR_OUTPUT_DIR=/var/lib/qr-redirect

VOLUME ["/var/lib/qr-redirect"]

EXPOSE 8081

ENTRYPOINT ["python3", "/app/qr_sync.py"]

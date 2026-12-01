FROM stevin-zoom:latest
COPY config.toml /app/config.toml
COPY mirror.py /app/mirror.py
EXPOSE 8080
ENTRYPOINT ["/usr/bin/tini", "--", "/opt/venv/bin/python", "/app/mirror.py"]
CMD ["serve"]

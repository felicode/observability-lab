# Dependencies only: the code is bind-mounted at /app by the lab topology,
# so editing the Python files only needs a container restart, not a rebuild.
FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt pytest==8.4.2
ENV PYTHONUNBUFFERED=1
EXPOSE 5000
# "::" = listen on IPv6 and IPv4. With 0.0.0.0 the IPv6 port mapping (used by
# "localhost" on macOS) gets an empty reply.
CMD ["python", "-m", "flask", "--app", "app", "run", "--host", "::", "--port", "5000"]

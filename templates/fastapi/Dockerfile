FROM devhub/base:latest

USER root
COPY starter/ /opt/starter/

RUN pip install --no-cache-dir --break-system-packages -r /opt/starter/requirements.txt
RUN chown -R dev:dev /opt/starter

FROM devhub/base:latest

USER root
COPY starter/ /opt/starter/

# Python dependencies are installed globally so the pre-built starter remains
# usable after it is copied into the persistent home volume.
RUN pip install --no-cache-dir --break-system-packages -r /opt/starter/backend/requirements.txt

# Node dependencies are installed in the starter; node_modules is relocatable.
RUN cd /opt/starter/frontend && npm install

RUN chown -R dev:dev /opt/starter

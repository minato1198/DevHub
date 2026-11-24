FROM devhub/base:latest

USER root
COPY starter/ /opt/starter/

RUN cd /opt/starter && npm install && npm cache clean --force
RUN chown -R dev:dev /opt/starter

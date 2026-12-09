# Plex Channel Creator runs inside the Kometa image: plexapi and PyYAML are already
# there, and it can run kometa.py itself for "Update playlists".
# After Kometa updates: docker compose build --pull kometa-labels
FROM kometateam/kometa:latest

COPY app.py channels.py playlists.py plexdvr.py /labeler/
COPY static /labeler/static

EXPOSE 8383
ENTRYPOINT ["/tini", "-s", "--"]
CMD ["/.venv/bin/python3", "/labeler/app.py"]

# Plex Channel Creator runs inside the Kometa image: plexapi and PyYAML are already
# there, and it can run kometa.py itself for "Update playlists".
# After Kometa updates: docker compose build --pull kometa-labels
FROM kometateam/kometa:latest

# Deluge's RPC client, for the download manager (the image has no pip of its own)
RUN pip3 --python /.venv/bin/python3 install --no-cache-dir deluge-client==1.10.2

COPY app.py channels.py cleanup.py deleted.py downloads.py follow.py music.py onair.py playlists.py plexdvr.py plexlists.py seasons.py /labeler/
COPY static /labeler/static

EXPOSE 8383
ENTRYPOINT ["/tini", "-s", "--"]
CMD ["/.venv/bin/python3", "/labeler/app.py"]

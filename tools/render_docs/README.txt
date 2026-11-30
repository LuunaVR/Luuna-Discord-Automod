Renders the pictures used in the README and the documents. Nothing here is a screenshot of a live system.

diagrams.py draws docs/assets/diagrams/*.mmd with Mermaid in a headless Microsoft Edge (through Playwright) into a light and a dark transparent PNG each. build.py renders the bot's real message layouts with made up data into the screenshots and the demo GIF (needs Edge and Pillow). media.py re-encodes every PNG and GIF with ffmpeg so no metadata remains and checks the result.

Install Playwright and Pillow only in throwaway virtual environments under .local (they are not project dependencies), run the scripts, and delete the environments afterwards. The steps are in docs/development.md.

preview.py puts every diagram on white and on a dark page, into .local/render-out/preview, so it can be checked by eye. diagrams.py accepts diagram names to draw only those.

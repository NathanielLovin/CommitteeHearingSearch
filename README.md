# Congressional Committee Hearing Transcription and Search

Created for FAI's Hacking the Think Tank. Scrape comittee hearing links, transcript them using Whisper or built in captions, and then search them using ColBERT.

Vibe coded, half finished proof of concept/prototype. The most import files are crawl_hearings.py, download_captions.py, House/crawl_house.py, House/cawl_energycommerce.py, House/download_audio.py and House/modal_whisperx.py

Needs restructuring and cleaning up. Claude adds a lot of unnessary complexity (there doesn't need to be comand line arguments for every single file, for example).
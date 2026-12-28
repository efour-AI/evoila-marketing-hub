# evoila deck generator

Builds an evoila walking deck (PPTX + PDF) for one row in the Airtable **Deck Requests** table
(evoila Content Portal base) and writes both files back to the row.

## The slide library (Word) is the master

All on-slide copy and speaker notes come from the Walking Deck slide library Word doc, kept with its
version history in the Airtable table **Slide Library Versions**. Every deck is built from the newest
row whose Status is **Live**.

To publish a new version: add a row, type the version (for example `v12`), attach the .docx, leave
Status empty. The automation "Slide library: check new version" fires this repo's `check-library` event.
The check builds the full library from the doc, writes a report (missing lines, placeholders still in
brackets, lines the generator does not use), attaches the library PowerPoint, sets the row to Live and
retires the previous Live row. If the doc cannot be read, the row is set to Problems found and decks keep
using the previous version. Kevin gets an email either way.

To roll back: set the bad version to Retired and an older version to Live.

Layout, icons and diagrams live in code (`build_library.py` in the engine zip on the Deck Assets table).
Each slide's table in the doc must keep its columns (Variant | On-slide copy | Design spec | Speaker notes)
and its line labels ("Headline:", "Card 1, Title:", "Audience line:" ...). Black notes become speaker
notes; red notes go under OWNER NOTES.

## Flow for a deck

1. Someone submits the request page (audience, framing, prospect, date, presenters, meeting notes).
2. Airtable automation "Deck request: plan and build" clears the old plan and research, sets
   Status = Building and fires `build-deck`. (No Airtable AI.)
3. `.github/workflows/build-deck.yml` runs `build.py`. When the row has no plan, Claude (`ai_steps.py`)
   picks the slides and writes talking points, and in parallel researches the two data slides with web
   search. Both are saved to the row. If a Claude step fails, the deck still builds (default slides, no
   data slides) and the reason goes in Market data check.
4. `build.py` then runs `run_request.py`: downloads the master template, the engine zip and the Live
   slide library doc, builds the deck, puts the talking points in the speaker notes, converts to PDF with
   LibreOffice and uploads both files to the row. Status = Ready (or Error with detail).
5. `review.py prepare` saves one picture per slide (Slide previews) and the on-slide text (Slide text),
   then ticks Review ready. Airtable automation "Deck ready: email requester" then emails the requester a
   link to review the deck on the hub (docs/deckreview) and sets Status = In review. Requesters without a
   hub link get the files attached, as before.
6. On the review page each slide gets Looks good or Needs work. A note is rewritten into new slide copy
   by Claude (Make scenario "evoila Deck Review API"), shown before and after, then kept or undone.
   Changes can also be typed by hand. "Wrong for everyone" sends the change to Kevin's Library Fixes table.
   Progress saves as they go (Review state). Submit sets Status = Finalizing.
7. Airtable automation "Deck review: build the final" fires `finalize-deck`; `review.py finalize` applies
   the kept changes to the PPTX text (layout, logo and colors untouched), keeps the old files in Earlier
   versions, writes Review summary and sets Status = Final. "Deck final: email requester" sends the final
   PowerPoint and PDF, sends Kevin his copy with the changes and library fixes, and sets Status = Sent.

Repo secrets needed: `ANTHROPIC_API_KEY` (Claude API key, with web search enabled in the Claude Console)
and `AIRTABLE_TOKEN` (Airtable personal access token with `data.records:read` and
`data.records:write` on the evoila Content Portal base).

The repo is public, so the build logs print no request data or slide copy.
To run by hand: Actions tab, "Build walking deck", Run workflow, paste the record ID and the mode
(`build-deck` or `check-library`).

## One-pager (docs/onepager, onepager/)

The evoila US one-pager is rebuilt from the May 2026 InDesign file as `onepager/template.html` (layout,
colors, badges, logo, fonts) plus the words, which live in the Airtable table **One-pager Versions** (Copy
field, JSON in the `onepager/copy.json` format). The Current row is what the hub shows and sends.

1. On the hub page (docs/onepager) anyone with a hub link describes a change, or picks an older version and
   makes it current again. Make scenario "evoila Hub One-pager" (6920302) adds a row with Status = Building.
2. Airtable automation "One-pager: build new version" fires `onepager-build`; `.github/workflows/onepager.yml`
   runs `onepager/onepager.py`: Claude applies the change to the current words, then every version must pass
   `onepager/rules.json` (no VCSP, no em dashes, evoila lowercase) and the fit check (each box measured in
   Chrome; text that no longer fits fails). Claude gets two tries to fix a problem. It passes: PDF and preview
   are attached, the row becomes vN and Current, the old one Previous. It fails: Problems found, the reason is
   on the row, the requester gets an email ("One-pager: version not published") and the current version stays.
3. Sending: the sender picks one or two people for the contact box at the bottom (from **One-pager
   Contacts**, editable on the page). The hub adds a **One-pager Sends** row (Status = Preparing);
   "One-pager: prepare send" fires `onepager-send`, which renders the Current words with those contacts,
   checks they fit, attaches the PDF and sets Queued. "One-pager: send" then emails it with the sender in CC
   and as reply-to, and sets Status = Sent. If the contacts don't fit: Problems found, and "One-pager: send
   failed, tell the sender" emails the reason.
4. Download it: same form, "Download it" mode (Make route opcopy). The Sends row is Kind = Download; the job
   renders the copy (contacts plus any "changes just for this copy", applied by Claude with the same checks,
   never saved as a version) and sets Status = Ready; the page shows the download link. Contact boxes shrink
   their text to fit (down to 6pt) before the fit check fails, and 10-digit phones are formatted.

To ban another word on the one-pager, add it to `onepager/rules.json`. Layout changes are made in
`template.html` by hand (check with `python onepager/onepager.py --local onepager/copy.json out/`). The callout box grows, and the intro
above it is limited to two lines, when the callout text is over 130 characters.

## Library item viewer (docs/index.html, library_previews.py)

Clicking a Resource Library item (or its Preview button) on the hub opens a viewer: Details on the right, the
file flipped through slide by slide or page by page (arrows, arrow keys, swipe, thumbnails, a clickable
contents list), a line under each slide saying what it covers, and the download buttons at the bottom.
Recent decks built on the hub open the same viewer from their Slide previews.

- Data lives on the Resource Library row: Details, Slide guide (JSON: n, title, about), Slide previews,
  Previews built from. Edit Details and Slide guide by hand in Airtable whenever you like.
- `library_previews.py` (hub-jobs, mode `library-previews`, also run after every `index-library`) draws the
  previews for any row whose file changed, and drafts Slide guide and Details with Claude only when they are
  empty or the page count changed.
- The viewer loads through Make scenario "evoila Hub Library Viewer" (6998407): `resget` returns one library
  row (only if Show on hub), `deckpeek` returns a deck's previews and slide titles. Same hub links as the rest.

## Stock picks (hub section "Stock picks", stock_picks.py)

Weekly contest: at the end of the marketing call each person names one stock. Airtable table **Stock Picks**
(tblBbD5cXBJtKoyC5), one row per person per week.

1. `.github/workflows/stock-picks.yml` runs Wednesday afternoons/evenings and once a day. `stock_picks.py` reads the newest
   "Marketing and Sales Weekly Sync" in Call Transcripts that has no picks yet, Claude pulls out who picked what, each
   ticker is checked on Yahoo Finance, and a row is added per person (Status = Waiting for start price, or Check this if
   the ticker isn't found).
2. Start price = closing price (3:00 PM Central) on the call day (Status = Live). End price = price at 1:00 PM Central seven
   days later (Status = Final).
3. The hub reads the rows and live prices through Make scenario "evoila Hub Stocks" (7000206): `a=picks` lists the
   table, `a=quotes&s=AMD,VRT` returns current prices. The page ranks this week live, and the leaderboard rolls a
   $100 stake through every week's pick (compounded).

4. **Add a pick** on the hub (top of Stock picks): anyone types a ticker for the next Wednesday whose 3:00 PM Central close
   hasn't happened yet, and can change it until that close. Make scenario "evoila Hub Stock Pick Entry" (7099979,
   hook 3084076) works out the week in Central time, checks the ticker on Yahoo Finance and upserts one row per person
   per week on **Entry key** (`Week of|Person`). Kevin can also enter a pick for someone else, or for the week already
   running (its start price is cleared and relocks at that week's close on the next job run). A pick typed on the hub
   wins over the call notes for that person. Everyone else's ticker stays hidden on the hub until the close.
5. **No pick = cash**: a week without a pick counts as 0% (the $ carries over). The hub's Pick history shows it as Cash.
6. **Pick history** on the hub: a chart of each person's $100 week by week, and every pick with start, end, change,
   place that week and the $ after it. Filter by person for picks, up weeks, average week, best and worst.
7. **Weekly recap email**: right after the Wednesday close (first job run after 3:05 PM Central; waits until 6:00 PM for
   the new week's picks), `send_recap()` writes one **Stock Recaps** row (tblrzHpdzCTDSoYtN) per player: the week that
   just ended, the $100 leaderboard and the new picks, with their personal hub link. Airtable automation "Stock recap:
   email the leaderboard" sends each row from kevin@efour.ai. To resend a week: delete that week's Stock Recaps rows;
   the next job run writes them again.

To fix a misheard pick: edit Ticker on the row (clear Start price too if it was already locked), then run the workflow
by hand from the Actions tab. To add a pick by hand: add a row with Week of, Person and Ticker.

Trash talk: Airtable table **Stock Talk** (tblamxVjGmwuqwDnW). The hub posts through the same Make scenario
(`a=talkpost`); From comes from the sender's personal link, so nobody can post as someone else. Delete a row to take a
comment down. The $100 is a one-time buy-in that rides every week's pick (compounded).
Emails: Airtable automation "Stock talk: tell them someone talked trash" emails the person a comment is aimed at (or, when
the pick's owner fires back in their own thread, the last person who talked trash to them). The email never shows the
comment; its link (`#t=<token>&go=stocks&th=<person>`) opens the hub on that thread.

## Explore research (docs/research)

Static page: what people watched across all 190 VMware Explore 2026 on-demand videos (views pulled from
vmware.com/explore/video/search on 2026-11-12), by topic and by fit with what evoila sells. The data is embedded in
the page; to refresh it, rebuild the page from a new pull. The page itself is public (like every page in docs/), so it
holds only the research.

The Explore 2027 session ideas load only with a hub link, through Make scenario "evoila Hub Explore Ideas"
(7016111, hook 3059126). Airtable tables **Explore 2027 Ideas** (tblROwwllTRKr7ce2) and **Explore 2027 Idea Notes**
(tblm4VrKFVqS7OAZP).

- `a=ideas` lists ideas and notes. `a=save` saves an idea's title, primary and secondary track, session type, level,
  co-speakers, why, watch-out and abstract draft (an empty track saves as blank). `a=note` adds a note. `a=add` adds an idea for a speaker. `a=status` sets Status (Brainstorming, Ready for
  Kevin, Deck in progress, Submitted, Dropped). Last edited by, Ready by and a note's From come from the sender's
  personal link, so nobody can write as someone else.
- Anyone with a hub link can edit any idea and add notes. Only Kevin sees the full status menu.
- Airtable automation "Explore idea: ready, tell Kevin" emails Kevin when an idea's Status becomes Ready for Kevin.
- The page carries Broadcom's Explore 2027 submission guidelines (title and abstract rules, session types and speaker
  limits, levels). Each idea shows live checks against those rules: title under 100 characters, abstract under 1,100
  (aim 700 to 850), acronyms spelled out, full VMware product names, no "9.x", level allowed for the session type, and a
  named co-speaker.

## Video posts (docs/review, Airtable field Video)

A personal LinkedIn post can be a video (the vertical talking-bubble videos made with the kit in the project's
`Content Automation/motion/talking-bubble/`). It goes through the same review and approval as an image post.

1. In **LinkedIn Posts - Personal**, add a row like any other post (Post Title Preference, Post Copy, Author / Profile,
   Date Posted, First Comment URL) with Status = Pending Marketing Review, and drop the MP4 into the **Video** field.
   Leave Image empty. Keep the file under about 200 MB (a 30 s 1080x1920 render is about 3 MB).
   Easier: open the post on the marketing review page (admin link) and press **Add a video** under the preview. It takes
   an MP4 up to 3.5 MB, sends it base64 to the Author Desk API (`a=video`, admin only, route modules 230-232: clear the
   Video field, upload the attachment, respond), then reloads the post. Bigger files go into Airtable by hand. The hub's
   post list also reads the Video field (module 104, fields[17]).
2. The marketing review page and the author's review page play the video in the LinkedIn preview, tagged "Video post";
   the queue strip shows "Video" instead of a thumbnail, and the Create image button is hidden. The list view and the
   hub's post list show it too. No Make change was needed for this: the Author Desk API already returns every field.
3. Send to author, approve, ask for changes, hold and decline work exactly as for image posts (same Status values, same
   emails and daily reminders).
4. Posting: Make scenario "evoila Personal LI Posting" (4877327) has a video route per author ("<name> - video",
   LinkedIn "Create a User Video Post", upload by link from the Airtable attachment). Each image route skips rows that
   have a Video. "Post it now" on self-serve posts still needs an Image, so video posts go out on their scheduled date.

## Animated videos (docs/review, video_jobs.py, video/)

The hub makes the talking-bubble videos itself (the look Kevin approved on Tom's video, 2026-12-03: round speaker
bubble, word-by-word captions, evoila tech scenes, "Message me on LinkedIn" end card). Glen, Mark, Andrew and Tom's
posts only.

1. The speaker records the script on their phone (upright, 20 to 60 seconds, ending with the ask).
2. The recording goes on the post's **Video Recording** field. Today (no Make, Kevin 2026-12-07): marketing drops the
   phone video into that field in Airtable (the review page links to the row). Optional later: set `VRECHOOK` in
   docs/review to a Make webhook that adds 3 MB parts (`rec_<upload>_<part>_of_<n>.bin`) to Video Recording, and the
   **Animated video** box shows an upload button too (blueprint in the project files; costs about 4 Make operations
   per 3 MB).
3. The page then calls the Airtable automation **Post video: animate it** (`AVHOOK`), which checks the link, saves the
   script in **Video Script**, notes "Animating the video…" in Self-serve note and fires `render-video`.
4. `.github/workflows/render-video.yml` runs `video_jobs.py`: joins the newest complete upload, turns it upright and
   evens the voice (-14 LUFS), transcribes it word by word with faster-whisper (the script fixes the spelling of
   VCF, vSAN, evoila.com/us...), trims the dead air, finds the face, has Claude plan 3 to 5 scenes on the spoken words
   (templates stack, query, graph, pipeline, cta; every time and label is checked before drawing; if Claude fails a
   simple graph + end card plan is used), renders 1080x1920 with `video/render_ev.py` (about a minute), keeps it under
   4.8 MB and puts it in **Video**. The plan is saved in **Video Plan**; older uploads are removed from Video Recording.
   Self-serve note says "Video ready <date>" or "The video couldn't be made: <reason>".
5. The review page shows the new video in the preview. From there it is a normal video post (see Video posts above).

Re-render: "Animate this recording" reuses Video Plan when it was made from the same recording, so a hand edit to
Video Plan in Airtable changes the scenes without planning again; tick "Plan new scenes" to plan from scratch. By hand:
Actions tab, "Render animated video", record ID and replan 0 or 1.

To change the look, edit `video/render_ev.py` (the evoila section at the bottom). Check stills locally with
`python video/render_ev.py frames job.json 2 6 10`. Needs ffmpeg, pillow, numpy and opencv-python-headless 4.x
(OpenCV 5 dropped the face detector this uses).

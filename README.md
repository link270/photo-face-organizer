# Family Faces

Find out who appears in your photo collection and how often. Family Faces scans a folder and its subfolders on your computer, groups similar faces, and opens a local review screen. Your original images stay in place.

## Open the app on Windows

Once the environment and models are installed, double-click **Open Organizer.cmd**. Keep its terminal window open while using the app. Choose **Scan folder**, paste the path to your photo collection, then choose **Start scan**.

For a fresh checkout, run these commands in PowerShell from the repository folder. They use Python 3.12 and [uv](https://docs.astral.sh/uv/).

```powershell
uv venv --python 3.12 .venv
uv pip install --python .venv/Scripts/python.exe -r requirements.txt
.\.venv\Scripts\python.exe -m organizer setup
.\.venv\Scripts\python.exe -m organizer serve
```

The setup command downloads and verifies two OpenCV models totaling about 39 MB. Scanning and review work offline afterward. The server listens on `127.0.0.1` and opens your browser. Press Ctrl+C in the terminal to stop it.

## Review people and read the distribution

1. Start with **People**, sorted by most photos. Each card shows the number and percentage of scanned photos containing that person. Open a group to see its faces, then select a face to see its source photo.
2. **Rename** adds an optional name. To correct several assignments, choose **Select faces**, mark the faces to remove, and choose **Separate selected**. Each selected face gets its own unnamed group. You can do this in a confirmed group too. For a single correction, use **Separate** on the face. Use **Confirm group** once its faces look right.
3. Open a person you recognize and choose **Find more matches**. Start with the closest suggestions. You can widen the search to include weaker resemblances. Inspect the suggested groups, select the ones that belong to the person, and choose **Merge selected**. Counts update and the next suggestions use the enlarged group. Confirming a group makes all its current faces available as examples. A few clear examples from different ages and angles can help.
   If you already know two groups belong together, **Merge groups** also lets you choose them directly. This works even when a childhood and adult group look too different to appear as a suggestion. **Undo last merge** restores one group at a time, including groups accepted in a batch.
4. For suggestions that mostly look right, choose **Auto-merge suggested** on the person's page. Scroll through the close matches and click any face to exclude it. Click it again to include it. When the included faces look right, click **Merge included faces**. Excluded faces stay in their original groups, even when you accept other faces from those groups. Switch to **Weaker matches** for a separate pass. If multiple included faces come from one photo, choose **Show conflicting faces** to pick which one belongs to this person.
5. Download **People summary** for one row per person, or **Photo appearances** for one row per person per image. A family portrait with three people appears in three rows in the appearances report. Each of those people gets one photo toward their total, so percentages can add up to more than 100%. The denominator includes every successfully indexed photo, including those with zero detected faces.

Groups start as provisional. Similarity across a lifetime can vary considerably, and relatives can resemble each other. The matcher uses conservative defaults and keeps ambiguous faces in separate groups. Confirmed examples help group future photos. New automatic assignments still appear under **Needs review**.

### Review by photo

Open **Review photos** to browse the collection one picture at a time. **Needs review** includes photos with an unconfirmed face and photos with no detections that you have yet to check. Open a photo to see its detected faces. Confirm an assignment when it looks right, or ignore a face you do not want to categorize. Ignoring a face removes that occurrence from matching, people totals, and reports. You can find it again under **Ignored faces** and restore it.

Use **No detected faces** to inspect pictures where the detector missed someone. Under **Tag a person**, choose an existing group or enter a new name. You can tag several people in a group photo. These manual appearances count toward each person's distribution. Recognition still relies on detected face crops. Choose **Mark checked** when you finish, even if the photo is a landscape with nobody to add.

### Teach the organizer one face at a time

Name at least one group, then open **Guided review** from the People screen. Compare the unknown face with the example for the proposed person. Open the source photo if you need more context.

- **Yes** adds the face to that person as a confirmed example for future matching. The card shows how many very similar faces from other photos will also move. Those additional assignments stay provisional. Only the face you personally confirm teaches the next round.
- **No** records that this face belongs to someone else. The organizer tries the next plausible named person for the same face when one is available. If it runs out of plausible people, the face stays in its original group and the review moves on.
- **Ignore face** skips this occurrence altogether. You can restore it in photo review under **Ignored faces**.
- **Undo last answer** reverses the latest guided answer, including any faces linked by that answer. Answers are saved in the local catalog, so you can close the review and come back later.

### Regroup after confirming more faces

Choose **Regroup unconfirmed faces** on the People screen to compare the existing library with your confirmed examples. The pass uses saved face measurements and can run whenever you confirm more faces. Confirming examples from different ages or angles gives the same person several appearances to match against. Confirmed unnamed groups can also receive matches.

Inspect the proposed moves by destination, exclude any you disagree with, then apply the preview. Suggested faces must closely resemble a confirmed example and have a clear lead over competing people. Ambiguous faces stay where they are. Moved faces remain provisional until you confirm them. **Undo last merge** restores the latest regroup batch in one step.

Regroup remembers guided rejections and any faces you separate from a group starting with this version. Earlier versions did not record which group a separated face came from, so those faces can appear in the preview again.

## Scan and export from the terminal

```powershell
.\.venv\Scripts\python.exe -m organizer scan "D:\Family Photos"
.\.venv\Scripts\python.exe -m organizer export --out private/exports
```

- `people.csv` includes stable person IDs, names, review status, face counts, distinct photo counts, reviewed face counts, and percentage of the collection.
- `appearances.csv` includes person IDs, names, review status, relative photo paths, and face counts for each person/photo pair.

The scanner supports JPEG, PNG, WebP, BMP, TIFF, and HEIC/HEIF. It uses the first image of a multi-frame file and respects orientation metadata. Each file path counts as one photo, including duplicate copies in different locations. Size and modification time determine which files need another scan. After a complete folder walk, missing photos drop out of the reports. Unreadable images are reported and any earlier catalog entries for them are kept.

## Local storage

The default catalog is `private/catalog.sqlite3`. It contains the source folder path, face crops, face locations, numeric face embeddings, names, and review history. The `private/` directory is ignored by Git. Keep a backup of this folder if you want to retain your review work. Stop the app and any scans before copying it.

Each catalog tracks one source folder. To use a separate collection, supply a different database path before the command. The downloaded models are shared.

```powershell
.\.venv\Scripts\python.exe -m organizer --db private/second-album.sqlite3 serve --port 8766
```

Detection uses [OpenCV YuNet](https://github.com/opencv/opencv_zoo/tree/48b10fa505aeb51fbd127fc60a5c660040e823b7/models/face_detection_yunet). Face alignment and embeddings use [OpenCV SFace](https://github.com/opencv/opencv_zoo/tree/48b10fa505aeb51fbd127fc60a5c660040e823b7/models/face_recognition_sface).

## Run the workflow tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

These tests use synthetic face vectors to check age-group merges, distinct photo counts, review persistence, and undo.

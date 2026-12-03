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
2. **Rename** adds an optional name. If a group contains a different person, use **Separate face** to give that face its own group. Use **Confirm group** once its faces look right.
3. To combine childhood and adult photos, open the group you want to keep, choose **Merge groups**, and select the other group. Counts update immediately. The matcher can use examples from both groups on future scans. **Undo last merge** restores the earlier assignments. Newer assignments remain available for review.
4. Download **People summary** for one row per person, or **Photo appearances** for one row per person per image. A family portrait with three people appears in three rows in the appearances report. Each of those people gets one photo toward their total, so percentages can add up to more than 100%. The denominator includes every successfully indexed photo, including those with zero detected faces.

Groups start as provisional. Similarity across a lifetime can vary considerably, and relatives can resemble each other. The matcher uses conservative defaults and keeps ambiguous faces in separate groups. Confirmed examples help group future photos. New automatic assignments still appear under **Needs review**. The sidebar counts photos with unreviewed faces and photos with no detections.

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

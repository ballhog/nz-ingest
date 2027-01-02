# Changelog

All notable changes to this project will be documented in this file.

## \[1.8.2] - 2027-01-02

### Changed

* The day a photo was taken decides its folder, then the date in its name, and the date it was last saved only when there is nothing else. Until now a photo without a date taken was filed by the date an editor last saved it, and called that its capture date. The batch now says which one was used.
* Photos without any date inside but with one in the name are filed instead of parked in `_undated`.

### Fixed

* `.xmp` and `.aae` files (location, tags, edits) always stay with their photo: when it is renamed, parked, left alone or filed anyway. `x.jpg.xmp` is recognized as well as `x.xmp`.
* If a duplicate brings an `.xmp` and the archive's copy has none, the `.xmp` goes to the archive's copy. If both have one and they differ, the new one is parked with the duplicate, and the batch says when only that one holds a location.
* Two photos with identical `.xmp` files, from the same spot, both keep theirs.

## \[1.8.1] - 2026-12-31

### Fixed

* Insta360 videos were called cut short. The camera writes its motion data behind the end of the video, outside the format; the check now stops where the video ends. One that is really cut short has lost that block and is still found.
* JPEGs that a phone rounded up with a long run of zeros were called cut short.
* Empty files that photo and video apps keep inside their own libraries are no longer on the list of files that need a look. Empty photos and videos in there still are, and so is anything empty among the originals.
* The files on that list are checked again at every start, so a better check clears them without a full rescan.

## \[1.8.0] - 2026-12-30

### Added

* `_Incoming` in the archive folder is a second drop folder when it exists (`NZ_INCOMING`, empty switches it off).
* Damaged pieces inside Sony's compressed raws are found on arrival. The file is quarantined, so the card can be copied again. It misses about one in thirty, and other raws are only searched for holes.
* A date that can't be right (in the future, where a camera starts without its clock set, or before the camera came out) is asked about instead of filed.
* A conflict shows both pictures side by side, with park, use the new one, keep both, or leave it. If the one in the archive is the damaged one, it says so. Undo turns every choice around.
* An optional password (button at the bottom). `/api/state`, `/api/job` and `/api/archive-stats` keep answering without it, with numbers only. Forgotten: delete `login.json` next to the database and restart.
* HEIC photos, iPhone videos and Sony videos are filed by the time on their own clock.
* Tests: `python3 -m unittest discover tests`.

### Changed

* Groups that need a decision come first in a batch.
* Changing anything needs the header `X-Ingest: 1`, so another website can't press buttons here.
* Photo libraries and similar app bundles in a drop folder are left alone and named.
* A copy over the network has to be finished on disk, not just at full size, before a batch forms, and a file that changed after the check isn't moved.

### Fixed

* A photo that was moved out of the archive and dropped again was parked as a duplicate of its own old entry. A scan now forgets files that are gone and follows files that moved, and nothing is called a duplicate before the other file was looked at.

## \[1.7.2] - 2026-12-30

### Changed

* Real photos instead of drawn ones. The archive scene of the screen saver shows random photos of the current year (in early January, until the new year has a dozen, the year before). Sample frames, the sorting scene and the Sample Frames panel show random photos from 2023 on. The screen saver picks new ones every hour.
* They are JPEG and raw files; HEIC can't be shown in most browsers. The app reads the small preview inside a file, or the whole JPEG if it has none, and never writes to it. Until a photo is loaded, and if there is none to show, the drawn picture stays.

### Added

* `/api/photos` and `/api/photo/<number>`: that random pick, and one small picture without its place and serial number. Anyone who can open this page can see them.

## \[1.7.1] - 2026-12-30

### Changed

* While Firmware checks for an update, the spinning eye fills its panel and sits in the middle of it.

## \[1.7.0] - 2026-12-30

### Changed

* The page has the netrunner look: numbered panels on one screen, a thin status strip at the top, and only lists scroll. Under 960px the panels stack. Every function is where it was: scan, + hashes, full rescan, scan drop, review, undo, firmware.
* After "install & restart" the page waits for the restart and loads the new version by itself.

### Added

* Screen saver, after 10 minutes, with the key S or the button. A minute per scene: the archive, every year as a landscape, sample frames, cameras, the hours photos are taken, integrity, folders, sorted files, and a running scan. The pictures are drawn from the time a photo was taken; no photo is read for them.
* Full screen, with the button or the key F.
* `/api/shape`: the archive as a whole, kept for ten minutes.

### Fixed

* Requests could fail when several pages were open, because they shared one database connection. Every request reads on its own now.



## \[1.6.3] - 2026-09-03

### Added

* Testing Continuous Integration / Continuous Deployment



## \[1.6.2] - 2026-09-03

### Added

* Continuous Integration / Continuous Deployment

## \[1.6.1] - 2026-09-03

### Added

* TrueNAS SCALE Helm chart deployment support
* Custom repository structure for TrueNAS app catalog
* Kubernetes deployment and service templates
* Configuration values for storage paths and environment variables

### Changed

* Migrated to Helm-based deployment for TrueNAS

## \[1.6.0] - Previous Version

Earlier versions are documented in the git history.


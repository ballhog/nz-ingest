# Changelog

All notable changes to this project will be documented in this file.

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


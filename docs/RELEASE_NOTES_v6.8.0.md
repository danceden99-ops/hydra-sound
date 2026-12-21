# Hydra Sound v6.8.0

Adds multi-unit **LAN Leader / Follower** cluster control, auto-discovery, remote updates, profile switching, profile linkage rules, and diagnostic logging.

## Highlights
- **Leader / Follower Roles** (`Configure → Leader & followers`, `backend/app/network/cluster.py`):
  - Configure each unit as **Standalone**, **Leader**, or **Follower** with a unique network name.
  - **Single-leader guard:** rejects setting a second Leader on the LAN (`HTTP 409`) and logs/displays a warning if two Leaders advertise simultaneously.
  - Zero-config UDP multicast beacon discovery (`239.69.10.253:5360`) + periodic HTTP status polling (`GET /api/v2/cluster/self`).
- **Leader Summary Screen** (`frontend/v2/views/configure/cluster.js`):
  - Displays every discovered follower's **Name**, **IP:port**, **Hydra version**, **Online / Offline** status, **Available profiles**, and **Active profile**.
  - **Update follower:** trigger any online follower to install the latest Hydra Sound release.
  - **Switch follower profile:** switch any online follower to any profile already defined on that follower.
  - **Delete offline/missing follower:** removes it from the summary; if discovered again later, it automatically reappears.
- **Profile Linkage:**
  - Map Leader profile changes to **All Followers (`*`)** or specific follower UUIDs (specific rules override wildcard `*`).
  - Hooked directly into `POST /api/v2/profiles/activate`.
- **Diagnostic Logging:**
  - Downloaded `hydrasound.log` header (`backend/app/system/logheader.py`) now includes `# cluster:` summary on both Leaders and Followers, plus each follower's summary row on Leaders.
  - Live `[cluster]` events logged for startup, config saves, discovery/updates, offline transitions, leader conflicts, remote updates, profile switches, and deletions.
- **Tests:** Added `backend/tests/test_cluster.py`.

## Upgrading
Install **v6.8.0** from **Maintain → Updates** or with `git pull` on the box. All settings are kept.

# Flagsmith TUI

A terminal matrix for viewing project feature flags across environments and
toggling environment-specific states.

## Setup

Create a `.env` file in this directory with:

```dotenv
FLAGSMITH_URL=https://api.flagsmith.com/api/v1
FLAGSMITH_MASTER_KEY=your-master-api-key
FLAGSMITH_PROJECT_ID=your-numeric-project-id
```

Install dependencies into the virtual environment and launch:

```powershell
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python app.py
```

The master API key is used only by the local terminal client and is never
displayed. The API URL may be the server root or an `/api/v1` URL.

## Controls

- Arrow keys: move through feature/environment cells.
- `Space`: toggle the selected cell. Environments whose names contain `prod`
  require confirmation first.
- `e`: edit the selected flag's value. Press Enter or choose Save to submit;
  leave the input blank to clear it. A persisted environment state is required.
- `r`: reload the matrix from Flagsmith.
- `q`: quit.

Direct toggling and value edits are unavailable for environments using
versioned flags; edit and publish those changes through the Flagsmith dashboard.

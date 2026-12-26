# Chess Analyzer

Review your finished chess.com games on your own computer. Stockfish finds your mistakes, and the app shows them on a board and explains them in plain words, without chess notation.

- Yellow squares for wrong moves, red for blunders and game-losing moves
- A green arrow for the move you should have played, with the reasons why
- A list of your mistakes and misses, your accuracy, and an estimate of the rating you played at

You don't need a chess.com password or API key. The app only reads public games.

## What you need

- Python 3.9 or newer
- Stockfish
- A recent version of Chrome, Firefox, Edge or Safari
- An internet connection to load your games (the analysis itself runs offline)

## Setup on Ubuntu

**1. Install Stockfish and Python's venv tool**

```bash
sudo apt update
sudo apt install stockfish python3-venv
```

If apt can't find `stockfish`, run `sudo add-apt-repository universe`, then try again.

**2. Put the files in one folder**

```
chess-analyzer/
├── server.py
├── review.html
└── README.md
```

`server.py` and `review.html` must be in the same folder.

**3. Create a virtual environment and install the one dependency**

```bash
cd chess-analyzer
python3 -m venv .venv
source .venv/bin/activate
pip install chess
```

## Setup on macOS or Windows

Follow the same steps, with these differences:

| | macOS | Windows |
|---|---|---|
| Install Stockfish | `brew install stockfish` | Download it from [stockfishchess.org](https://stockfishchess.org) and unzip it |
| Create the environment | `python3 -m venv .venv` | `py -m venv .venv` |
| Activate the environment | `source .venv/bin/activate` | `.venv\Scripts\activate` |

On Windows, tell the app where Stockfish is when you start it:

```
python server.py YOUR_USERNAME --engine "C:\path\to\stockfish.exe"
```

## Run it

```bash
source .venv/bin/activate
python server.py YOUR_USERNAME
```

Replace `YOUR_USERNAME` with your chess.com username. Your browser opens at <http://127.0.0.1:8000>. Press Ctrl+C in the terminal to stop.

### Options

| Option | What it does | Default |
|---|---|---|
| `--time 1` | Seconds Stockfish spends on each position. Higher is slower but more accurate. | `0.3` |
| `--engine PATH` | Where Stockfish is, if it isn't found automatically | found automatically |
| `--port 8080` | Use a different port | `8000` |
| `--no-browser` | Don't open the browser on start | off |

## Using it

1. Pick a game from the list. Mistakes appear while Stockfish works.
2. Read "Where you went wrong" at the top left for a summary of the game.
3. Press **Next mistake** to go through your errors one by one.
4. Press **Show me on the board** to watch the better moves being played.

| Key | Action |
|---|---|
| `←` `→` | Previous or next move |
| `Home` `End` | Start or end of the game |
| `N` | Your next mistake |
| `F` | Flip the board |

### What the labels mean

The app compares your winning chances before and after each move.

| Label | Meaning |
|---|---|
| Inaccuracy | Cost you 10 to 19 percentage points |
| Mistake | Cost you 20 to 29 points |
| Blunder | Cost you 30 points or more |
| Miss | You let a chance go, such as a checkmate or an opponent's mistake |

Accuracy and "Played like" are this app's own estimates, so they won't match chess.com's numbers. The rating is hidden for players who made fewer than 6 moves.

## Troubleshooting

**"Stockfish not found"**
Find it with `which stockfish` or `ls /usr/games/stockfish`, then pass that path with `--engine`.

**"review.html is missing"**
Move `review.html` into the same folder as `server.py`, then refresh the page.

**"No module named 'chess'"**
Activate the virtual environment, then run `pip install chess`.

**"Address already in use"**
The app is already running in another terminal. Stop it there, or start this one with `--port 8080`.

**"Could not reach chess.com"**
Check your internet connection and try again.

**A new game isn't in the list**
Press **Load games** again. chess.com can take a while to publish finished games.

**Analyze a game again from scratch**
Finished reviews are saved in the `.review_cache` folder. Delete that folder to start fresh.

## Fair play

Use this only on finished games. Getting engine help during a live game breaks chess.com's rules and can get your account banned.

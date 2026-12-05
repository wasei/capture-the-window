# Capture the Window

Linux (X11) 用のスクリーンショットツールです。Python ファイル1つで動きます。

Print キーに割り当てて使います。Print を押すと画面がその場で止まり、
撮りたいウィンドウや範囲を選んで撮影します。
Windows の Screenpresso のような操作感を目指して作りました。

## 機能

- 画面を止めた状態で、ウィンドウにマウスを合わせるとハイライトされ、クリックでそのウィンドウを撮影
- ドラッグで範囲選択（ウィンドウや画面の端に吸着します）。マウスを離すとそのまま撮影されます
- 撮影と同時に、ファイルへの保存とクリップボードへのコピーが行われます
- 撮った画像は履歴ポップアップにサムネイルで残ります
  - クリックで再コピー、ダブルクリックで開く、右クリックでメニュー（開く／フォルダを開く／ゴミ箱へ、など）
  - ポップアップの位置と大きさは記憶され、次回も同じ場所に出ます
  - サムネイルの大きさは、ポップアップ内のスライダーか Ctrl+ホイールで変えられます

## 動作環境

- Linux / X11
- Python 3.10 以上
- PyQt6、python-xlib

検証した環境：Linux Mint 22 (Cinnamon / Xorg)、モニタ3台
（4K を表示スケール2倍＋両脇に FHD）。

```sh
# Ubuntu / Mint の例
sudo apt install python3-pyqt6 python3-xlib
```

## インストール

```sh
cp capture_the_window.py ~/.local/bin/capture-the-window
chmod +x ~/.local/bin/capture-the-window
```

まずデーモンを起動します（ログイン時の自動起動に登録しておくと便利です）。

```sh
~/.local/bin/capture-the-window daemon
```

あとは、使いたいキー（Print など）に次のコマンドを割り当ててください
（Cinnamon なら「キーボード → ショートカット → カスタム」）。

```sh
python3 ~/.local/bin/capture-the-window capture
```

コマンド一覧：

| コマンド | 動作 |
|---|---|
| `capture` | 画面を止めて選択撮影 |
| `full` | カーソルのあるモニタをそのまま撮影 |
| `cancel` | 選択をやめる |
| `quit` | デーモンを終了 |

## 設定

ポップアップ内の歯車ボタンから変更できます（保存先フォルダ、形式 PNG/JPEG、
ポップアップが消えるまでの秒数）。設定は
`~/.local/share/capture-the-window/config.json` に保存されます。

## ライセンス

MIT License

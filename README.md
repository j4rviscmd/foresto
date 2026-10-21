# forest

AIエージェントでの並行開発時に、プロジェクトの独立した作業コピーを作成するCLIツール。

`git worktree add` で git 管理ファイルをチェックアウトし、`.forest.toml` の `share` 設定で非 git 管理ファイル（`.env`、`node_modules` など）をコピーする。依存関係による構築エラーを減らしつつ、並行作業が可能。作業コピーは git worktree として登録されるため、`lazygit` などで切り替えが可能。

## インストール

```bash
# uv（推奨）
uv tool install -e .

# pip
pip install -e .
```

## 使い方

### サマリ

|             コマンド              |      用途      |                  実行例                   |
| --------------------------------- | -------------- | ----------------------------------------- |
| `forest --version`                | バージョン確認 | `forest --version`                        |
| `forest start <base_path> <name>` | 作業コピー作成 | `forest start ./my-app quick-silver-moon` |
| `forest finish <name>`            | 作業コピー削除 | `forest finish quick-silver-moon`         |
| `forest list`                     | 作業コピー一覧 | baseディレクトリから実行                  |

### バージョン確認

```bash
forest --version
```

### 作業コピーの作成

```bash
forest start <base_path> <name>
```

- `base_path` — コピー元のプロジェクトパス（絶対・相対どちらも可）
- `name` — 識別名（kebab-case。例: `quick-silver-moon`）

例:

```bash
forest start ./my-app quick-silver-moon
# → .worktrees/quick-silver-moon
```

実行後:
- `git worktree add` で git 管理ファイルがチェックアウトされる
- `.forest.toml` の `[start].share` に定義された非 git 管理ファイルがコピーされる
- 作業コピー内で `name` を名前とする git ブランチが自動作成される
- stdout に相対パスが出力される（呼び出し元でキャプチャ可能）

### 作業コピーの削除

```bash
forest finish <name>
```

base プロジェクトのディレクトリから実行。

例:

```bash
cd my-app
forest finish quick-silver-moon
```

実行後:
- 未プッシュのコミットがある場合は警告して停止する(squashマージでリモースブランチが削除済みの場合、`gh pr view`でMERGEDかつマージ時点のHEADと一致すれば続行する)
- `git worktree remove` で作業ディレクトリが削除される
- 現在のブランチで `git pull` が自動実行される
- local ブランチが自動削除される
- `.forest.toml` の finish コマンドが base ディレクトリで実行される

`--no-pull` オプションで `git pull` をスキップ可能:

```bash
forest finish --no-pull quick-silver-moon
```

### 作業コピーの一覧

```bash
forest list
```

base プロジェクトのディレクトリから実行。

## 設定

`.forest.toml` をプロジェクトルートに配置。コマンドによって探索先が異なる。

|    コマンド     |           探索先           |                   説明                   |
| --------------- | -------------------------- | ---------------------------------------- |
| `forest start`  | `{base_path}/.forest.toml` | ユーザーが指定したプロジェクトパス直下   |
| `forest finish` | `{cwd}/.forest.toml`       | コマンド実行時のカレントディレクトリ直下 |

```toml
[start]
commands = ["npm install"]
share = [".env", "node_modules"]

[finish]
commands = ["npm install"]
```

- `[start].commands` — worktree 作成後に作業コピー内で実行
- `[start].share` — 非 git 管理ファイルを作業コピーにコピーするパターン
  - Basename パターン（`/` なし）: 任意の深さで名前にマッチ（例: `.env`、`node_modules`）
  - Path パターン（`/` あり）: プロジェクトルートからの相対パスにマッチ（例: `secrets/local.env`）
  - シンボリックリンクはリンクとして保持してコピー（pnpm の `node_modules` 等の構造を維持）。Windows でシンボリックリンク作成権限がない場合は実体コピーにフォールバック + 警告
- `[finish].commands` — 削除完了後に base ディレクトリで実行

ファイルがない場合は何も実行されない。

## 典型的なワークフロー

```text
1. forest start ./my-app add-auth-feature
2. cd .worktrees/add-auth-feature
   （add-auth-feature ブランチが自動作成済み）
3. （作業・コミット・プッシュ・PR作成・マージ）
4. cd ../..
5. forest finish add-auth-feature
   → git pull が自動実行され、マージ済みの変更が base に反映される
   → local ブランチが自動削除される
```

## 終了コード

| コード |                                意味                                 |
| ------ | ------------------------------------------------------------------- |
| 0      | 成功                                                                |
| 1      | base_path が存在しない                                              |
| 2      | name が kebab-case ではない                                         |
| 3      | worktree が既に存在する                                             |
| 4      | git worktree の作成に失敗                                           |
| 5      | start コマンドの実行に失敗                                          |
| 6      | .worktrees/ が見つからない（base ディレクトリ以外で finish を実行） |
| 7      | worktree が見つからない                                             |
| 8      | finish コマンドの実行に失敗                                         |
| 10     | git pull の実行に失敗                                               |
| 11     | git worktree の削除に失敗                                           |
| 12     | 未プッシュのコミットが検出された（finish 時）                       |
| 13     | .forest.toml の share パターンが不正                                |

## ライセンス

MIT

## Rust 移植

Python プロトタイプで要件を確認した後、Rust に移植予定。

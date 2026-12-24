# セキュリティポリシー

## 脆弱性の報告

脆弱性を見つけたときは、公開の issue には書かず、GitHub の
**Private vulnerability reporting**(リポジトリの Security タブ → "Report a vulnerability")から報告してください。

報告には、次を含めてください。

- 影響(何ができてしまうか)
- 再現手順
- 影響を受ける版(コミットやタグ)

## 秘密情報の扱い

- このリポジトリは公開です。**トークン、API キー、実際の ID・ホスト名・ドメイン、データは入れません。**
  実際の設定と秘密は、リポジトリの外に置きます([docs/DESIGN.md](docs/DESIGN.md) の 3.5 節)。
- 秘密や研究室の情報が誤って入ってしまったときは、[docs/INCIDENT.md](docs/INCIDENT.md) の手順に従ってください。
  まず、その秘密を無効にします。
- コミット前の検査(pre-commit)と CI で、`gitleaks` とダミー値の検査(`scripts/check_examples.py`)を実行しています。

## 対象

最新の `main` を対象にします。現時点では、リリース済みの版はありません。

# Visual Basic .NET grammar

Source: https://github.com/CodeAnt-AI/tree-sitter-vb-dotnet

Pinned revision: `cfca210ce8fdcb5245bd9cd5c47ce0a21a8488d5`

Upstream's `grammar.js` declares MIT licensing and credits CodeAnt AI. Its
`package.json` also declares MIT. The pinned tree has no standalone license file;
the original attribution and license declaration remain in `grammar.js`.

Trailmark retains the upstream grammar and corrects these source forms:

- Class inheritance and implementation clauses follow the header terminator.
- `Sub`, `Function` and `Property` headers can end in a member `Implements` list.
  Each target includes an interface qualifier and a member name.
- Generic type argument lists include their `(Of ...)` parentheses.
- Generic type parameter declarations also include their `(Of ...)` parentheses.
- Calls distinguish `(Of ...)` from value arguments and identifiers such as `offset`.
- Parameter and argument lists allow implicit line breaks inside parentheses.
- Local assignments, named arguments and binary expressions allow a line break after the operator.
- Local `Dim name As New Type(...)` declarations retain the constructor expression.
- Import statements retain explicit type or namespace aliases.
- Blank and comment lines can precede and separate file-level options and imports.
- Balanced comment-only regions can nest in file headers.
- Method and parameter attributes can appear on the declaration line.
- Primitive type names can receive static member access in expressions.
- Local array declarations retain their empty or explicit bounds.
- Cast and `GetType` expressions distinguish type names from calls.
- Array creation keeps bounds and element types separate from object
  construction with `With` or `From` initializers.
- `Using resource As New Type(...)` has an explicit construction expression.
- Constructor arguments do not become array type suffixes.
- Qualified constructor names include all dotted type components before arguments.
- A type can contain nested classes, structures, interfaces, enums and delegates.
  Standard modules can only appear at file or namespace scope.
- `REM` comments require a keyword boundary and do not consume `Remaining`.
- Interpolated literal text takes precedence over comment trivia.
- Classes and structures accept operator blocks, including `Operator CType`.
- `AddHandler` and `RemoveHandler` statements have separate event and handler
  expressions and allow a line break after the comma.
- Single-line `Sub` lambdas accept call statements, including bare calls.
  Single-line `Function` lambdas retain expression bodies.
- Longer identifiers such as `form`, `Callback` and `AddressOfFactory` take
  precedence over keyword prefixes in handler expressions and bodies.

The grammar name is `vb` to use Trailmark's shared native binding. Generated C
sources remain build artifacts; the pinned tree-sitter CLI generates them for
source distributions and wheels.

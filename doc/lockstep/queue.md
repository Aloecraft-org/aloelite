# Queue

Work the operator assigns to the owner. States: open, answered.
To answer: write under Answer and change the state to `answered`.
The operator applies answered items and deletes them.

## A requirement for deleting a volume

State: open

doc/REQUIREMENTS.md says how a volume is made and placed (VOL-1 to
VOL-4) and nothing about deleting one. Both engines can now delete a
volume (`delete_volume`, issue #32). The requirement is yours to write.
This is the text the operation was built to, to change or discard:

> **VOL-5** : A volume may be deleted. Deleting a volume removes the
> volume, its root, every node and edge that references it, their
> content, and every mount and lock on it, as one atomic change. Other
> volumes are unaffected, and content one of them shares with it is
> retained. A volume with a valid mount is not deleted unless the
> caller explicitly overrides.

Answer:

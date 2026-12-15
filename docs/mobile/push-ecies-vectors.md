# Push preview known answers, version 1

Vendor [push-ecies-vectors.json](push-ecies-vectors.json) unchanged into the Swift and Kotlin test targets.
All private keys and nonces are public **test-only** values. Keep them out of application builds. The vectors
were generated independently with Node's crypto library (prime256v1 ECDH, HKDF and AES-GCM). Python checks
both the sender and a reference receiver in `users/tests/test_preview.py`.

Require `format_version == 1` and `test_only == true`. Treat vector IDs as stable. Add a new format version
for incompatible schema changes. The wire version is separately encoded as the string `route.v`.
Every binary field uses canonical unpadded base64url. Decode binary fields before comparison.

## Positive vectors

1. Decode `recipient_private` and `ephemeral_private` as unsigned 32-byte big-endian P-256 scalars.
   `recipient_public` and `pv.epk` are uncompressed SEC1 points (04 followed by two 32-byte coordinates).
   Validate the curve and match the registered `kid` exactly before attempting decryption.
2. Join the six strings in `route` in the order `v|origin_id|session_id|notification_id|event_id|type`
   with literal pipes. The UTF-8 bytes must equal `aad`. Preserve decimal event IDs as strings, including
   9223372036854775807. Use canonical lowercase hyphenated UUIDs.
3. Check the ECDH result against `shared_x`, retaining leading zero bytes. Derive `aes_key` with HKDF-SHA256,
   32 zero bytes of salt and `hkdf_info` (UTF-8 `sp-push-v1|` followed by the AAD), output length 32 bytes.
4. APNs carries the `pv` object. Parse the FCM string `fcm_pv` once to obtain the same object. `pv.iv` equals
   the 12-byte `nonce`. Split the final 16 bytes of `pv.ct` as the GCM tag. Authenticate the AAD and decrypt.
   Compare bytes with `plaintext` before parsing the UTF-8 JSON into `content`. The sender serializes title,
   body and badge in that order without spaces, ASCII escaping of Unicode or normalization.

## Negative vectors

Start with the positive vector named by `base`. Overlay any supplied `route` or `pv` fields by name.
A null member removes that member. A null `pv` omits the entire envelope. A supplied `recipient_private`
replaces the local scalar, with null representing a deleted key. Keep the original registered `kid`. Always
rebuild AAD and HKDF info from the modified route. Apply each negative independently.

The expected rejection stage is in `error`. Check route canonicality (`route`), preview presence (`absent`),
required fields (`envelope`), registered ID (`key_id`), canonical base64url (`encoding`), point validity
(`point`), IV size (`nonce`), tag size (`ciphertext`), key availability (`key_unavailable`) and AES-GCM
authentication (`authentication`). For `registration: true`, also submit the changed point or ID as
`preview_pubkey` or `preview_kid` with the other valid registration field and expect rejection.

No failure may reveal detail or change the badge. Apply the native origin, session and lock policy independently
before displaying anything. Revoke messages never carry a preview. The provider tests also check omission of
oversized previews on both transports.

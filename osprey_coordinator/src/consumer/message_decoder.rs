use anyhow::{anyhow, Result};
use convert_case::{Case, Casing};
use prost::Message as ProstMessage;
use prost_types::Timestamp;
use serde::Deserialize;
use serde_json::Value;
use time::{Format, OffsetDateTime};

use crate::{
    coordinator_metrics::OspreyCoordinatorMetrics,
    metrics::counters::StaticCounter,
    proto::{
        self, osprey_coordinator_action::ActionData, osprey_coordinator_action::SecretData,
        Action as OspreyProtoAction,
    },
    snowflake_client::SnowflakeClient,
};

pub async fn decode_proto_message(
    message_data: &[u8],
    ack_id: u64,
    message_timestamp: Timestamp,
    snowflake_client: &SnowflakeClient,
    metrics: &OspreyCoordinatorMetrics,
) -> Result<proto::OspreyCoordinatorAction> {
    let osprey_proto_action = OspreyProtoAction::decode(message_data)?;
    let action_id = if osprey_proto_action.id == 0 {
        metrics.action_id_snowflake_generation_proto.incr();
        snowflake_client.generate_id().await?
    } else {
        osprey_proto_action.id
    };
    let action_name = osprey_proto_action
        .data
        .ok_or_else(|| anyhow!("missing action data"))?
        .to_string()
        .to_case(Case::Snake);
    Ok(proto::OspreyCoordinatorAction {
        ack_id,
        action_id,
        action_name,
        action_data: Some(ActionData::ProtoActionData(message_data.into())),
        secret_data: None,
        timestamp: Some(message_timestamp),
    })
}

/// Coerces a producer-supplied action id to `u64`.
///
/// Producers disagree on the id field's type: Pub/Sub-style actions carry a
/// string id, Kafka input-stream actions an integer `action_id`. Both forms
/// are accepted here so a message is never dropped over the id's JSON type.
fn coerce_action_id(id: Option<Value>) -> Result<Option<u64>> {
    match id {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(id)) => id
            .parse::<u64>()
            .map(Some)
            .map_err(|_| anyhow!("invalid action id {id:?}: expected a u64 string")),
        Some(Value::Number(id)) => id
            .as_u64()
            .map(Some)
            .ok_or_else(|| anyhow!("invalid action id {id}: expected an unsigned integer")),
        Some(other) => Err(anyhow!(
            "invalid action id {other}: expected a string or integer"
        )),
    }
}

/// Returns the time of an action carried by a Kafka input-stream envelope.
///
/// `send_time` is when the action happened, and is what the Python worker uses
/// when it reads the same topic directly. The record's own timestamp is when it
/// was ingested, which is much later for backfilled events, so it is only a
/// fallback for envelopes without a usable `send_time`.
fn envelope_timestamp(send_time: Option<Value>, message_timestamp: Timestamp) -> Timestamp {
    // Not `Timestamp::from_str`: in prost-types 0.12 it panics on a truncated
    // time such as "2026-01-01T".
    match send_time
        .as_ref()
        .and_then(Value::as_str)
        .map(|send_time| OffsetDateTime::parse(send_time, Format::Rfc3339))
    {
        Some(Ok(send_time)) => Timestamp {
            seconds: send_time.unix_timestamp(),
            nanos: send_time.nanosecond() as i32,
        },
        _ => {
            tracing::warn!(
                {send_time = ?send_time},
                "missing or invalid send_time, using the message timestamp"
            );
            message_timestamp
        }
    }
}

/// Decodes the JSON action format of the non-proto input streams.
///
/// Two payload shapes share this decoder:
/// - a MsgPack-wrapped JSON document (`{"id": "123", "name": ..., "data":
///   ...}`), which is what Pub/Sub-style producers publish, and
/// - the raw JSON envelope published to the Kafka input stream
///   (`{"send_time": ..., "data": {"action_id": 123, "action_name": ...,
///   "data": ...}}`), whose nested action carries an integer action id.
///
/// The Kafka envelope must be decoded from the raw bytes instead of through
/// MsgPack: its leading `{` byte is a MsgPack positive fixint, so the
/// MsgPack-only path used to fail with "cannot use int as string" and drop
/// every one of these messages.
pub async fn decode_msgpack_json_message(
    message_data: &[u8],
    ack_id: u64,
    message_timestamp: Timestamp,
    snowflake_client: &SnowflakeClient,
    metrics: &OspreyCoordinatorMetrics,
) -> Result<proto::OspreyCoordinatorAction> {
    use msgpack_simple::MsgPack;

    #[derive(Deserialize, Debug)]
    struct Action {
        // `action_id` and `action_name` are the Kafka input-stream spellings of
        // `id` and `name`; the id is coerced to u64 by `coerce_action_id`.
        #[serde(default, alias = "action_id")]
        id: Option<Value>,
        #[serde(alias = "action_name")]
        name: String,
        data: Value,
        #[serde(default)]
        secret_data: Option<Value>,
    }

    // The Kafka input-stream envelope wraps the action in a `data` object.
    #[derive(Deserialize, Debug)]
    struct KafkaStreamMessage {
        #[serde(default)]
        send_time: Option<Value>,
        data: Action,
    }

    let wrapped_json = match MsgPack::parse(message_data) {
        Ok(decoded) => decoded.as_string().ok(),
        Err(_) => None,
    };

    let (action, timestamp) = match wrapped_json {
        Some(action_json) => (
            serde_json::from_str::<Action>(&action_json)?,
            message_timestamp,
        ),
        None => {
            let message = serde_json::from_slice::<KafkaStreamMessage>(message_data)?;
            let timestamp = envelope_timestamp(message.send_time, message_timestamp);
            (message.data, timestamp)
        }
    };

    let serde_json_vec = serde_json::to_vec(&action.data)?;
    let optional_secret_data = match &action.secret_data {
        Some(secret_data) => Some(SecretData::JsonSecretData(serde_json::to_vec(secret_data)?)),
        _ => None,
    };

    let action_id = match coerce_action_id(action.id)? {
        Some(action_id) => action_id,
        None => {
            metrics.action_id_snowflake_generation_json.incr();
            snowflake_client.generate_id().await?
        }
    };

    Ok(proto::OspreyCoordinatorAction {
        ack_id,
        action_id,
        action_name: action.name,
        action_data: Some(ActionData::JsonActionData(serde_json_vec)),
        secret_data: optional_secret_data,
        timestamp: Some(timestamp),
    })
}

#[cfg(test)]
mod tests {
    use msgpack_simple::MsgPack;
    use prost_types::Timestamp;
    use serde_json::{json, Value};

    use super::decode_msgpack_json_message;
    use crate::coordinator_metrics::OspreyCoordinatorMetrics;
    use crate::proto::osprey_coordinator_action::{ActionData, SecretData};
    use crate::proto::OspreyCoordinatorAction;
    use crate::snowflake_client::SnowflakeClient;

    /// The timestamp of the record itself, as opposed to its `send_time`.
    const MESSAGE_TIMESTAMP: Timestamp = Timestamp {
        seconds: 1_800_000_000,
        nanos: 0,
    };

    fn snowflake_client() -> SnowflakeClient {
        SnowflakeClient::new("http://localhost:8088".to_string())
    }

    fn json_action_data(action: &OspreyCoordinatorAction) -> Value {
        let Some(ActionData::JsonActionData(data)) = action.action_data.as_ref() else {
            panic!("expected json action data");
        };
        serde_json::from_slice(data).expect("action data should be valid JSON")
    }

    async fn decode(message_data: &[u8]) -> OspreyCoordinatorAction {
        decode_msgpack_json_message(
            message_data,
            42,
            MESSAGE_TIMESTAMP,
            &snowflake_client(),
            &OspreyCoordinatorMetrics::new(),
        )
        .await
        .expect("action should decode")
    }

    #[tokio::test]
    async fn test_decode_msgpack_wrapped_json_action_with_string_id() {
        let action_json = json!({
            "id": "123456789",
            "name": "guild_invite_created",
            "data": {"char": "abc"},
        });
        let encoded = MsgPack::String(action_json.to_string()).encode();

        let action = decode(&encoded).await;

        assert_eq!(action.ack_id, 42);
        assert_eq!(action.action_id, 123456789);
        assert_eq!(action.action_name, "guild_invite_created");
        assert_eq!(json_action_data(&action), json!({"char": "abc"}));
        assert!(action.secret_data.is_none());
    }

    #[tokio::test]
    async fn test_decode_msgpack_wrapped_json_action_with_integer_id() {
        let action_json = json!({
            "id": 123456789,
            "name": "guild_invite_created",
            "data": {"char": "abc"},
        });
        let encoded = MsgPack::String(action_json.to_string()).encode();

        let action = decode(&encoded).await;

        assert_eq!(action.action_id, 123456789);
        assert_eq!(action.action_name, "guild_invite_created");
        assert_eq!(json_action_data(&action), json!({"char": "abc"}));
    }

    #[tokio::test]
    async fn test_decode_kafka_input_stream_envelope_with_integer_action_id() {
        // The envelope published to the Kafka input stream. Its leading `{`
        // byte is a MsgPack positive fixint, which is what made the
        // MsgPack-only decoder drop these messages as "cannot use int as
        // string".
        let message = json!({
            "send_time": "2026-12-30T19:01:41Z",
            "data": {
                "action_id": 4711,
                "action_name": "nostr_kind_1984",
                "data": {
                    "event_id": "event",
                    "kind": 1984,
                    "tags": [["report", "nudity"]],
                },
            },
        });
        let encoded = serde_json::to_vec(&message).expect("envelope should serialize");

        let action = decode(&encoded).await;

        assert_eq!(action.action_id, 4711);
        assert_eq!(action.action_name, "nostr_kind_1984");
        assert_eq!(
            json_action_data(&action),
            json!({"event_id": "event", "kind": 1984, "tags": [["report", "nudity"]]})
        );
        assert!(action.secret_data.is_none());
    }

    #[tokio::test]
    async fn test_decode_kafka_input_stream_envelope_with_string_action_id() {
        let message = json!({
            "send_time": "2026-12-30T19:01:41Z",
            "data": {
                "action_id": "4711",
                "action_name": "nostr_kind_1985",
                "data": {"label_value": "nudity"},
                "secret_data": {"token": "secret"},
            },
        });
        let encoded = serde_json::to_vec(&message).expect("envelope should serialize");

        let action = decode(&encoded).await;

        assert_eq!(action.action_id, 4711);
        assert_eq!(action.action_name, "nostr_kind_1985");
        assert_eq!(json_action_data(&action), json!({"label_value": "nudity"}));
        match action.secret_data {
            Some(SecretData::JsonSecretData(secret_data)) => {
                let secret_data: Value = serde_json::from_slice(&secret_data).expect("valid JSON");
                assert_eq!(secret_data, json!({"token": "secret"}));
            }
            _ => panic!("expected json secret data"),
        }
    }

    fn kafka_envelope(send_time: Option<Value>) -> Vec<u8> {
        let mut message = json!({
            "data": {"action_id": 4711, "action_name": "nostr_kind_1984", "data": {}},
        });
        if let Some(send_time) = send_time {
            message["send_time"] = send_time;
        }
        serde_json::to_vec(&message).expect("envelope should serialize")
    }

    #[tokio::test]
    async fn test_decode_kafka_input_stream_envelope_uses_send_time_as_timestamp() {
        // 2026-01-01T00:00:00Z, in the spellings producers use: Python's
        // `isoformat()` (the nostr bridge), `Z`, and a non-UTC offset.
        for send_time in [
            "2026-01-01T00:00:00+00:00",
            "2026-01-01T00:00:00Z",
            "2026-01-01T02:00:00+02:00",
        ] {
            let action = decode(&kafka_envelope(Some(json!(send_time)))).await;

            assert_eq!(
                action.timestamp,
                Some(Timestamp {
                    seconds: 1_767_225_600,
                    nanos: 0,
                }),
                "send_time {send_time}"
            );
        }
    }

    #[tokio::test]
    async fn test_decode_kafka_input_stream_envelope_keeps_fractional_send_time() {
        let message = kafka_envelope(Some(json!("2026-01-01T00:00:00.250000+00:00")));

        let action = decode(&message).await;

        assert_eq!(
            action.timestamp,
            Some(Timestamp {
                seconds: 1_767_225_600,
                nanos: 250_000_000,
            })
        );
    }

    #[tokio::test]
    async fn test_decode_kafka_input_stream_envelope_without_usable_send_time() {
        for send_time in [
            None,
            Some(Value::Null),
            Some(json!("yesterday")),
            Some(json!("2026-01-01T")),
            Some(json!("2026-01-01T00:00:0")),
            Some(json!("2026-01-01T00:00:00+")),
            Some(json!(1767225600)),
        ] {
            let action = decode(&kafka_envelope(send_time.clone())).await;

            assert_eq!(
                action.timestamp,
                Some(MESSAGE_TIMESTAMP),
                "send_time {send_time:?}"
            );
        }
    }

    #[tokio::test]
    async fn test_decode_undecodable_message_fails() {
        let snowflake = snowflake_client();
        let metrics = OspreyCoordinatorMetrics::new();

        // A MsgPack value that is neither a wrapped JSON document nor a raw
        // JSON envelope.
        let result = decode_msgpack_json_message(
            &[0x93, 0x01, 0x02, 0x03],
            42,
            Timestamp::default(),
            &snowflake,
            &metrics,
        )
        .await;
        assert!(
            result.is_err(),
            "msgpack array should not decode as an action"
        );

        // A JSON document that is not a Kafka input-stream envelope.
        let result = decode_msgpack_json_message(
            br#"{"send_time": "2026-12-30T19:01:41Z"}"#,
            42,
            Timestamp::default(),
            &snowflake,
            &metrics,
        )
        .await;
        assert!(
            result.is_err(),
            "envelope without an action should not decode"
        );
    }
}

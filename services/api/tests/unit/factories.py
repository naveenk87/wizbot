"""factory-boy factories for unit test data. Add one per payload or model you need."""

from __future__ import annotations

import factory


class WhatsAppTextMessageFactory(factory.DictFactory):
    """One inbound text message, shaped like `entry[].changes[].value.messages[]`."""

    id = factory.Sequence(lambda n: f"wamid.TEST{n:06d}")
    sender = factory.Sequence(lambda n: f"4477009{n:05d}")
    timestamp = "1768469400"
    type = "text"
    text = factory.Dict({"body": factory.Faker("sentence")})

    class Meta:
        rename = {"sender": "from"}


class WhatsAppWebhookPayloadFactory(factory.DictFactory):
    """A full webhook body as Meta POSTs it, holding one text message by default."""

    object = "whatsapp_business_account"
    entry = factory.List(
        [
            factory.Dict(
                {
                    "id": "9876543210",
                    "changes": factory.List(
                        [
                            factory.Dict(
                                {
                                    "field": "messages",
                                    "value": factory.Dict(
                                        {
                                            "messaging_product": "whatsapp",
                                            "metadata": factory.Dict(
                                                {
                                                    "display_phone_number": "447700900000",
                                                    "phone_number_id": "1234567890",
                                                }
                                            ),
                                            "messages": factory.List(
                                                [factory.SubFactory(WhatsAppTextMessageFactory)]
                                            ),
                                        }
                                    ),
                                }
                            )
                        ]
                    ),
                }
            )
        ]
    )

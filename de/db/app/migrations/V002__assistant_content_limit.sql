ALTER TABLE app.chat_messages
    DROP CONSTRAINT chat_messages_content_length,
    ADD CONSTRAINT chat_messages_content_length CHECK (
        char_length(content) <= CASE WHEN role = 'assistant' THEN 16000 ELSE 8000 END
    );

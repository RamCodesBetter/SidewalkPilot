import sounddevice as sd

# Use the reported device indices to distinguish audio inputs from outputs; this query does not
# play or record audio.
print(sd.query_devices())

import time

# Programa kontrolinių taškų atkūrimo testavimui
n = 0
while True:
    n += 1
    with open("/var/lib/counter/count.txt", "w") as f:
        f.write(f"{n}\n")
    time.sleep(1)

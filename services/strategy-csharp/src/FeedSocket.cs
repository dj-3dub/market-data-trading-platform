using System.Net;
using System.Net.Sockets;
using System.Runtime.InteropServices;

// One datagram plus what the kernel knows about its arrival.
//   KernelRxNs: CLOCK_REALTIME when the packet entered the receiving stack
//               (SO_TIMESTAMPNS); 0 if the kernel did not stamp it.
//   Drops:      cumulative datagrams this socket dropped because its receive
//               buffer was full (SO_RXQ_OVFL); null when not reported.
public readonly record struct FeedPacket(byte[] Buffer, int Length, long KernelRxNs, long UserRxNs, uint? Drops);

// Linux UDP multicast receiver. .NET sockets do not expose ancillary data, so
// receives go through recvmsg(2) directly. Constants are the asm-generic
// values shared by x86_64 and arm64 (64-bit time_t).
public sealed class FeedSocket : IDisposable
{
    private const int SOL_SOCKET = 1;
    private const int SO_RCVBUF = 8;
    private const int SO_RCVTIMEO = 20;
    private const int SO_TIMESTAMPNS = 35;
    private const int SO_RXQ_OVFL = 40;
    private const int EAGAIN = 11, EINTR = 4;
    private const int MaxDatagram = 65536;
    private const int ControlBytes = 128;

    [StructLayout(LayoutKind.Sequential)]
    private struct IoVec { public IntPtr Base; public nuint Length; }

    [StructLayout(LayoutKind.Sequential)]
    private struct MsgHdr
    {
        public IntPtr Name; public uint NameLength;
        public IntPtr Iov; public nuint IovLength;
        public IntPtr Control; public nuint ControlLength;
        public int Flags;
    }

    [DllImport("libc", SetLastError = true)]
    private static extern nint recvmsg(int fd, ref MsgHdr message, int flags);

    private readonly Socket socket;
    private readonly int fd;
    private readonly IntPtr buffer = Marshal.AllocHGlobal(MaxDatagram);
    private readonly IntPtr control = Marshal.AllocHGlobal(ControlBytes);
    private readonly IntPtr iov = Marshal.AllocHGlobal(Marshal.SizeOf<IoVec>());

    public IPAddress Group { get; }
    public int Port { get; }
    public int ReceiveBufferBytes { get; }

    public FeedSocket(IPAddress group, int port, IPAddress? localInterface, int requestedReceiveBuffer, TimeSpan pollTimeout)
    {
        if (!OperatingSystem.IsLinux() || IntPtr.Size != 8)
            throw new PlatformNotSupportedException("The multicast feed receiver needs 64-bit Linux");
        if (group.AddressFamily != AddressFamily.InterNetwork || (group.GetAddressBytes()[0] & 0xF0) != 0xE0)
            throw new ArgumentException("FEED_GROUP must be an IPv4 multicast address");
        Group = group; Port = port;
        socket = new Socket(AddressFamily.InterNetwork, SocketType.Dgram, ProtocolType.Udp) { Blocking = true };
        try
        {
            socket.SetSocketOption(SocketOptionLevel.Socket, SocketOptionName.ReuseAddress, true);
            // The kernel caps this at net.core.rmem_max (and doubles it for
            // bookkeeping); ReceiveBufferBytes reports what was granted.
            socket.SetRawSocketOption(SOL_SOCKET, SO_RCVBUF, BitConverter.GetBytes(requestedReceiveBuffer));
            // Binding to the group, not INADDR_ANY, keeps other groups that
            // share the port (the drill or correctness feeds) off this socket.
            socket.Bind(new IPEndPoint(group, port));
            socket.SetSocketOption(SocketOptionLevel.IP, SocketOptionName.AddMembership,
                new MulticastOption(group, localInterface ?? IPAddress.Any));
            socket.SetRawSocketOption(SOL_SOCKET, SO_TIMESTAMPNS, BitConverter.GetBytes(1));
            socket.SetRawSocketOption(SOL_SOCKET, SO_RXQ_OVFL, BitConverter.GetBytes(1));
            var timeval = new byte[16];
            BitConverter.TryWriteBytes(timeval.AsSpan(0, 8), (long)pollTimeout.TotalSeconds);
            BitConverter.TryWriteBytes(timeval.AsSpan(8, 8), (long)(pollTimeout.TotalMicroseconds % 1_000_000));
            socket.SetRawSocketOption(SOL_SOCKET, SO_RCVTIMEO, timeval);
            var granted = new byte[4];
            socket.GetRawSocketOption(SOL_SOCKET, SO_RCVBUF, granted);
            ReceiveBufferBytes = BitConverter.ToInt32(granted);
            fd = (int)socket.SafeHandle.DangerousGetHandle();
        }
        catch { Dispose(); throw; }
    }

    public static long RealtimeNowNs() => (DateTime.UtcNow.Ticks - DateTime.UnixEpoch.Ticks) * 100;

    // Blocks for at most the poll timeout; returns null when nothing arrived.
    public FeedPacket? Receive()
    {
        while (true)
        {
            var vector = new IoVec { Base = buffer, Length = MaxDatagram };
            Marshal.StructureToPtr(vector, iov, false);
            var message = new MsgHdr { Iov = iov, IovLength = 1, Control = control, ControlLength = ControlBytes };
            var received = recvmsg(fd, ref message, 0);
            var userRx = RealtimeNowNs();
            if (received < 0)
            {
                var errno = Marshal.GetLastPInvokeError();
                if (errno == EINTR) continue;
                if (errno == EAGAIN) return null;
                throw new SocketException(errno);
            }
            long kernelRx = 0; uint? drops = null;
            var offset = 0;
            var controlLength = (int)message.ControlLength;
            while (offset + 16 <= controlLength)
            {
                var length = (int)Marshal.ReadInt64(control, offset);
                var level = Marshal.ReadInt32(control, offset + 8);
                var type = Marshal.ReadInt32(control, offset + 12);
                if (length < 16) break;
                if (level == SOL_SOCKET && type == SO_TIMESTAMPNS && length >= 32)
                    kernelRx = Marshal.ReadInt64(control, offset + 16) * 1_000_000_000 + Marshal.ReadInt64(control, offset + 24);
                else if (level == SOL_SOCKET && type == SO_RXQ_OVFL && length >= 20)
                    drops = (uint)Marshal.ReadInt32(control, offset + 16);
                offset += (length + 7) & ~7;
            }
            var copy = new byte[received];
            Marshal.Copy(buffer, copy, 0, (int)received);
            return new FeedPacket(copy, (int)received, kernelRx, userRx, drops);
        }
    }

    public void Dispose()
    {
        socket?.Dispose();
        Marshal.FreeHGlobal(buffer); Marshal.FreeHGlobal(control); Marshal.FreeHGlobal(iov);
    }
}
